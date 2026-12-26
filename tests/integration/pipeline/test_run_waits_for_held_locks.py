"""A run whose database lock is held by somebody else waits for it, and a stop ends that wait."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import Connection, event, select
from sqlalchemy.exc import OperationalError
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import RunStatus
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.enums import NodeStateStatus
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape import database, held_locks
from elspeth.core.landscape.execution import sink_effect_lifecycle
from elspeth.core.landscape.execution.node_states import NodeStateRepository
from elspeth.core.landscape.held_locks import LockWaitStopped, RunLockWaits
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import node_states_table, runs_table
from elspeth.core.landscape.schema import token_work_items_table as work_items
from elspeth.core.payload_ledger import inline, runtime
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.engine.admission import record_work_prevented
from elspeth.engine.orchestrator import leader_drain, resume, run_lifecycle
from elspeth.engine.orchestrator.processor_factory import build_row_processor
from elspeth.engine.orchestrator.run_state import interrupted_run
from elspeth.engine.orchestrator.types import ExecutionCounters
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline import test_barrier_hold_payload as barrier_hold_payload
from tests.integration.pipeline.test_barrier_hold_payload import build_pipeline, resume_pipeline, run_pipeline

_ROWS = 3
# In place of the shipped 80 s and 30 s, so that a hold of two seconds outlasts both.
_WINDOW = 0.6
_STANDING_MS = 100
_HOLD_SECONDS = 2.0


def write_settings(tmp_path: Path) -> Path:
    (tmp_path / "in.jsonl").write_text("".join(json.dumps({"id": number}) + "\n" for number in range(_ROWS)))
    (tmp_path / "payloads").mkdir(mode=0o700)
    config = {
        "sources": {
            "rows": {
                "plugin": "json",
                "on_success": "out",
                "options": {
                    "path": str(tmp_path / "in.jsonl"),
                    "format": "jsonl",
                    "schema": {"mode": "observed"},
                    "on_validation_failure": "discard",
                },
            }
        },
        "sinks": {
            "out": {
                "plugin": "csv",
                "on_write_failure": "discard",
                "options": {"path": str(tmp_path / "out.csv"), "schema": {"mode": "observed"}},
            }
        },
        "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}"},
        "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.dump(config))
    return path


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    return write_settings(tmp_path)


class _Holder:
    """Another process's long write transaction on the same database."""

    def __init__(self, path: Path, *, at_most: float = 30) -> None:
        self._path = path
        self._at_most = at_most
        self.taken = threading.Event()
        self.release = threading.Event()
        self._thread = threading.Thread(target=self._hold)

    def _hold(self) -> None:
        conn = sqlite3.connect(self._path, isolation_level=None, timeout=20)
        conn.execute("BEGIN IMMEDIATE")
        self.taken.set()
        self.release.wait(self._at_most)
        conn.execute("COMMIT")
        conn.close()

    def take(self, seconds: float | None) -> None:
        self._thread.start()
        assert self.taken.wait(20)
        if seconds is not None:
            threading.Timer(seconds, self.release.set).start()

    def end(self) -> None:
        self.release.set()
        if self._thread.ident is not None:
            self._thread.join(30)
            assert not self._thread.is_alive()


def _before_the_first(monkeypatch: pytest.MonkeyPatch, step: str, act: Callable[[], None]) -> None:
    """Call ``act`` just before the executing run first stores content, or first writes a plain record of its output."""
    done: list[bool] = []

    def once() -> None:
        if not done:
            done.append(True)
            act()

    if step == "content":
        shipped = runtime.RunPayloadPolicy.for_storage

        def brief(*, shared: bool) -> RunPayloadPolicy:
            policy = shipped(shared=shared)
            return replace(policy, operation_seconds=_WINDOW, limits=replace(policy.limits, lock_timeout_ms=_STANDING_MS))

        monkeypatch.setattr(runtime.RunPayloadPolicy, "for_storage", brief)
        acquire = LedgerStore.acquire_many

        def acquiring(self: LedgerStore, **request: Any) -> Any:
            if self.authority.token is not None:
                once()
                # The caller took its deadline before the lock was held.
            return acquire(self, **request)

        monkeypatch.setattr(LedgerStore, "acquire_many", acquiring)
        return
    fenced = sink_effect_lifecycle.fenced_leader_transaction

    @contextmanager
    def writing(*args: Any, **kwargs: Any) -> Iterator[Connection]:
        once()
        with fenced(*args, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(sink_effect_lifecycle, "fenced_leader_transaction", writing)


def _shorten_requests(monkeypatch: pytest.MonkeyPatch, holder: _Holder) -> None:
    """While the lock is held, one request for it waits 100 ms and not 5 s.

    Only on an engine that was opened before the hold: an opening engine checks that it has the shipped value.
    """
    configure = database.LandscapeDB._configure_sqlite

    def shortened(engine: Any, *args: Any, **kwargs: Any) -> None:
        # Registered first, so that it runs before the listener that begins the transaction.
        if not holder.taken.is_set():

            @event.listens_for(engine, "begin")
            def shorten(conn: Connection) -> None:
                if holder.taken.is_set():
                    conn.exec_driver_sql(f"PRAGMA busy_timeout={_STANDING_MS}")

        configure(engine, *args, **kwargs)

    monkeypatch.setattr(database.LandscapeDB, "_configure_sqlite", staticmethod(shortened))


def _delivered(tmp_path: Path) -> list[str]:
    return (tmp_path / "out.csv").read_text().splitlines()


def _status(tmp_path: Path) -> list[str]:
    conn = sqlite3.connect(tmp_path / "landscape.db")
    try:
        return [status for (status,) in conn.execute("SELECT status FROM runs")]
    finally:
        conn.close()


@pytest.mark.parametrize("step", ["content", "record"])
def test_a_run_outlives_a_lock_that_is_held_longer_than_its_budgets(
    settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    holder = _Holder(tmp_path / "landscape.db")
    _shorten_requests(monkeypatch, holder)
    _before_the_first(monkeypatch, step, lambda: holder.take(_HOLD_SECONDS))
    try:
        result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute", "--format", "json"])
    finally:
        holder.end()

    assert holder.taken.is_set()
    assert result.exit_code == 0, result.output
    assert _delivered(tmp_path) == ["id", "0", "1", "2"]
    assert _status(tmp_path) == ["completed"]
    # Nothing but the command's own events on stdout.
    assert all("event" in json.loads(line) and "level" not in json.loads(line) for line in result.stdout.splitlines())


@pytest.mark.parametrize("step", ["content", "record"])
def test_a_stop_ends_the_wait_after_some_time_and_leaves_an_interrupted_run(
    settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    holder = _Holder(tmp_path / "landscape.db")
    stop = threading.Event()

    @contextmanager
    def stoppable(*_callers: None, ends_waits: Callable[[], bool]) -> Iterator[tuple[threading.Event, Callable[[], StopCause]]]:
        # As a signal to the process does it.
        yield stop, lambda: StopCause.HOST

    monkeypatch.setattr(run_lifecycle, "stop_signal_context", stoppable)
    _shorten_requests(monkeypatch, holder)

    def take_and_stop_later() -> None:
        holder.take(None)
        threading.Timer(_HOLD_SECONDS, stop.set).start()

    give_up = RunLockWaits.give_up

    def given_back_right_after(waits: RunLockWaits) -> None:
        # So that the writes at the end of the run find the lock free.
        give_up(waits)
        holder.end()

    monkeypatch.setattr(RunLockWaits, "give_up", given_back_right_after)
    monkeypatch.setattr(held_locks, "_AFTER_A_STOP_SECONDS", 0.5)
    _before_the_first(monkeypatch, step, take_and_stop_later)
    try:
        result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute", "--format", "json"])
    finally:
        holder.end()

    assert result.exit_code == 3, result.output
    assert _status(tmp_path) == ["interrupted"]
    assert not (tmp_path / "out.csv").exists()
    (run_id,) = _run_ids(tmp_path)
    monkeypatch.undo()
    resumed = CliRunner().invoke(app, ["resume", run_id, "--settings", str(settings), "--execute", "--format", "json"])
    if step == "content":
        # The rows had not all been read. Any stop at that point needs a new run.
        assert resumed.exit_code == 1
        assert "source_not_exhausted" in resumed.output
        return
    assert resumed.exit_code == 0, resumed.output
    assert _delivered(tmp_path) == ["id", "0", "1", "2"]


def test_a_run_outlives_storage_that_is_slower_than_its_budgets(tmp_path: Path, settings: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No lock is held here: the file work of one payload operation takes longer than the operation may."""
    shipped = runtime.RunPayloadPolicy.for_storage

    def brief(*, shared: bool) -> RunPayloadPolicy:
        policy = shipped(shared=shared)
        return replace(policy, operation_seconds=1.0, limits=replace(policy.limits, completion_timeout_ms=200))

    install = inline._install
    took: list[float] = []

    def slow(*args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        if not took:
            time.sleep(_HOLD_SECONDS)
        took.append(time.monotonic() - started)
        return install(*args, **kwargs)

    monkeypatch.setattr(runtime.RunPayloadPolicy, "for_storage", brief)
    monkeypatch.setattr(inline, "_install", slow)
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert took[0] >= _HOLD_SECONDS
    assert _delivered(tmp_path) == ["id", "0", "1", "2"]


def _run_ids(tmp_path: Path) -> list[str]:
    conn = sqlite3.connect(tmp_path / "landscape.db")
    try:
        return [run_id for (run_id,) in conn.execute("SELECT run_id FROM runs")]
    finally:
        conn.close()


_LIFT = """
transforms:
  - name: lift
    plugin: value_transform
    input: buffered
    on_success: out
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: n
          expression: "row['id'] * 10"
"""


def _build_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, *, db: database.LandscapeDB | None = None
) -> dict[str, Any]:
    """A run that stops before its source is read to the end can go on only from a kept input."""
    kept = "      format: jsonl\n      snapshot_for_resume: true\n"
    monkeypatch.setattr(
        barrier_hold_payload, "_SOURCE_AND_SINK", barrier_hold_payload._SOURCE_AND_SINK.replace("      format: jsonl\n", kept, 1)
    )
    return build_pipeline(tmp_path, body, [{"id": number} for number in range(1, _ROWS + 1)], db=db)


def _claimed(env: dict[str, Any]) -> int:
    with env["db"].connection() as conn:
        return len(conn.execute(select(work_items.c.work_item_id).where(work_items.c.status == TokenWorkStatus.LEASED.value)).all())


def test_a_stopped_wait_inside_the_row_loop_leaves_the_loop_only_as_an_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handler around the whole run or resume counts no rows, so it must never see the stopped wait of a row."""
    # The stopped resume had claimed the first row, which was decided before, for writing. That claim
    # ends with its lease, five minutes as shipped.
    monkeypatch.setitem(build_row_processor.__kwdefaults__, "scheduler_lease_seconds", 2)
    monkeypatch.setitem(build_row_processor.__kwdefaults__, "scheduler_heartbeat_seconds", 1)
    env = _build_resumable(tmp_path, monkeypatch, _LIFT)
    transform, calls = RowProcessor._execute_transform_with_retry, 0
    around_the_run: list[str] = []
    prevented: list[bool] = []

    def stopped_on_the_second(self: RowProcessor, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise LockWaitStopped("a stop ended the wait")
        return transform(self, *args, **kwargs)

    def interruption(run_id: str, counters: ExecutionCounters | None = None) -> GracefulShutdownError:
        if counters is None:
            around_the_run.append(run_id)
        return interrupted_run(run_id, counters)

    for module in (run_lifecycle, leader_drain, resume):
        monkeypatch.setattr(module, "interrupted_run", interruption)
    for module in (leader_drain, resume):
        monkeypatch.setattr(module, "record_work_prevented", lambda work: prevented.append(True) or record_work_prevented(work))

    for execute in (run_pipeline, resume_pipeline):
        calls = 0
        with monkeypatch.context() as patch, pytest.raises(GracefulShutdownError) as stopped:
            patch.setattr(RowProcessor, "_execute_transform_with_retry", stopped_on_the_second)
            execute(env)
        assert calls == 2
        assert isinstance(stopped.value.__cause__, LockWaitStopped)
        assert _claimed(env) == (0 if execute is run_pipeline else 1)
        with env["db"].connection() as conn:
            assert conn.scalars(select(runs_table.c.status)).all() == [RunStatus.INTERRUPTED.value]
    assert (around_the_run, prevented) == ([], [True, True])

    assert resume_pipeline(env).status is RunStatus.COMPLETED
    assert sorted(json.loads(line)["n"] for line in env["output_path"].read_text().splitlines()) == [10, 20, 30]


def _stopped_attempts(env: dict[str, Any]) -> list[tuple[str, tuple[str, str, str] | None]]:
    """Every attempt that did not complete, with what its record says of it."""
    states = node_states_table.c
    with env["db"].connection() as conn:
        rows = conn.execute(select(states.status, states.error_json).where(states.status != NodeStateStatus.COMPLETED)).all()
    errors = [None if error is None else json.loads(error) for _, error in rows]
    return [
        (status, None if error is None else (error["type"], error["phase"], error["exception"]))
        for (status, _), error in zip(rows, errors, strict=True)
    ]


def _step(name: str, source: str, target: str) -> str:
    return f"""
  - name: {name}
    plugin: value_transform
    input: {source}
    on_success: {target}
    on_error: discard
    options:
      schema: {{{{mode: observed}}}}
      operations:
        - target: {name}
          expression: "row['id'] * 10"
"""


_THREE_STEPS = "\ntransforms:" + _step("first", "buffered", "one") + _step("second", "one", "two") + _step("third", "two", "out")


@pytest.mark.parametrize("found", ["lock given back", "lock still held", "disk full"], ids=lambda found: found.replace(" ", "-"))
def test_a_row_whose_lock_wait_was_stopped_goes_back_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: str) -> None:
    """The stop comes in the second of three steps of the second row. A resume does not wait for the claim's lease to end.

    The attempt ends as one that a host's stop handed back. When that cannot
    be written it stays open, and only a held lock is called one.
    """
    env = _build_resumable(tmp_path, monkeypatch, _THREE_STEPS)
    process = ValueTransform.process
    writes = {
        "attempt": (NodeStateRepository, NodeStateRepository.complete_node_state),
        "claim": (TokenSchedulerRepository, TokenSchedulerRepository.mark_failed),
    }
    holder = _Holder(tmp_path / "audit.db")
    ran: list[tuple[str, int]] = []
    returned: dict[str, float] = {}

    def stopped_once(self: ValueTransform, row: Any, ctx: Any) -> Any:
        step = (self.name if self.node_id is None else str(self.node_id), row["id"])
        ran.append(step)
        if len(ran) == 5:
            if found == "lock still held":
                monkeypatch.setattr(database, "_SQLITE_STANDING_BUSY_MS", _STANDING_MS)
                holder.take(None)
            for name, (repository, write) in writes.items():
                monkeypatch.setattr(repository, write.__name__, timed(name, write))
            raise LockWaitStopped("a stop ended the wait.")
        return process(self, row, ctx)

    def timed(name: str, write: Callable[..., Any]) -> Callable[..., Any]:
        def writing(*args: Any, **request: Any) -> Any:
            started = time.monotonic()
            try:
                if found == "disk full" and name not in returned:
                    raise OperationalError("UPDATE", {}, sqlite3.OperationalError("database or disk is full"))
                return write(*args, **request)
            finally:
                returned.setdefault(name, time.monotonic() - started)
                holder.end()

        return writing

    monkeypatch.setattr(ValueTransform, "process", stopped_once)
    with pytest.raises(GracefulShutdownError) as ended_by:
        run_pipeline(env)
    with env["db"].connection() as conn:
        assert conn.scalars(select(runs_table.c.status)).all() == [RunStatus.INTERRUPTED.value]
    if found != "lock given back":
        # One request for both writes, and not the caller's own limit of 80 s. The claim ends with its lease.
        assert list(returned) == (["attempt"] if found == "lock still held" else ["attempt", "claim"])
        assert max(returned.values()) < 10
        said = " ".join(vars(ended_by.value.__cause__)["__notes__"])
        assert ("the lock is still held" in said) is (found == "lock still held")
        assert said.count("OperationalError") == (2 if found == "disk full" else 0)
        assert _claimed(env) == 1
        assert _stopped_attempts(env) == [(NodeStateStatus.OPEN, None)]
        return
    assert list(returned) == ["attempt", "claim"]
    assert _claimed(env) == 0
    ended = (
        NodeStateStatus.FAILED,
        ("StartedWorkHandedBack", "transform_execution", "a stop ended the wait. The row goes back undecided."),
    )
    assert _stopped_attempts(env) == [ended]

    started = time.monotonic()
    assert resume_pipeline(env).status is RunStatus.COMPLETED
    assert time.monotonic() - started < 60
    delivered = [json.loads(line) for line in env["output_path"].read_text().splitlines()]
    assert sorted((row["id"], row["first"], row["second"], row["third"]) for row in delivered) == [
        (number, number * 10, number * 10, number * 10) for number in range(1, _ROWS + 1)
    ]
    # The second row begins its claim again, so its first step runs twice. No other step does.
    assert sorted(Counter(ran).values()) == [1] * (3 * _ROWS - 2) + [2, 2]
    with env["db"].connection() as conn:
        attempts = conn.execute(
            select(node_states_table.c.token_id, node_states_table.c.step_index, node_states_table.c.attempt).where(
                node_states_table.c.node_id.in_({node for node, _ in ran})
            )
        ).all()
    stopped = {token for token, _, attempt in attempts if attempt}
    assert len(stopped) == 1
    by_step: dict[int, list[int]] = {}
    for token, step, attempt in attempts:
        if token in stopped:
            by_step.setdefault(step, []).append(attempt)
    first, second, third = (sorted(by_step[step]) for step in sorted(by_step))
    # Every attempt of the new claim is above all that the stopped one recorded.
    assert (first, second, third) == ([0, 1], [0, 1], [1])
    assert _stopped_attempts(env) == [ended]
