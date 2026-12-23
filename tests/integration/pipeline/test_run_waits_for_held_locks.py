"""A run whose database lock is held by somebody else waits for it, and a stop ends that wait."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import Connection, event
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape import database
from elspeth.core.landscape.execution import sink_effect_lifecycle
from elspeth.core.payload_ledger import files, runtime
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.engine.orchestrator import run_lifecycle

_ROWS = 3
# In place of the shipped 80 s and 30 s, so that a hold of two seconds outlasts both.
_WINDOW = 0.6
_STANDING_MS = 100
_HOLD_SECONDS = 2.0


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    return path


class _Holder:
    """Another process's long write transaction on the same database."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.taken = threading.Event()
        self.release = threading.Event()
        self._thread = threading.Thread(target=self._hold)

    def _hold(self) -> None:
        conn = sqlite3.connect(self._path, isolation_level=None, timeout=20)
        conn.execute("BEGIN IMMEDIATE")
        self.taken.set()
        self.release.wait(30)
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
    """While the lock is held, one request for it waits 100 ms and not 5 s."""
    configure = database.LandscapeDB._configure_sqlite

    def shortened(engine: Any, *args: Any, **kwargs: Any) -> None:
        # Registered first, so that it runs before the listener that begins the transaction.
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
def test_a_stop_ends_the_wait_and_leaves_an_interrupted_run(
    settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    holder = _Holder(tmp_path / "landscape.db")
    stop = threading.Event()

    @contextmanager
    def stoppable() -> Iterator[threading.Event]:
        yield stop

    monkeypatch.setattr(run_lifecycle, "shutdown_handler_context", stoppable)
    _shorten_requests(monkeypatch, holder)

    def take_and_stop_later() -> None:
        holder.take(None)

        def stopped() -> None:
            stop.set()
            # The lock is given back only after the stop has had time to end the wait.
            threading.Timer(1.0, holder.release.set).start()

        threading.Timer(_HOLD_SECONDS, stopped).start()

    # Long enough that the record of the stop still meets the released lock.
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 1.6)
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

    verify = files.verify_member
    stored: list[float] = []

    def slow(*args: Any, **kwargs: Any) -> Any:
        stored.append(time.monotonic())
        if len(stored) == 1:
            time.sleep(_HOLD_SECONDS)
        return verify(*args, **kwargs)

    monkeypatch.setattr(runtime.RunPayloadPolicy, "for_storage", brief)
    monkeypatch.setattr(files, "verify_member", slow)
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert stored[1] - stored[0] >= _HOLD_SECONDS
    assert _delivered(tmp_path) == ["id", "0", "1", "2"]


def _run_ids(tmp_path: Path) -> list[str]:
    conn = sqlite3.connect(tmp_path / "landscape.db")
    try:
        return [run_id for (run_id,) in conn.execute("SELECT run_id FROM runs")]
    finally:
        conn.close()
