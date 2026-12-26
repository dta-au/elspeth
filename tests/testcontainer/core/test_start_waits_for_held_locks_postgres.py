"""The start, the takeover and the join of a run wait for rows that somebody else has locked in PostgreSQL, and a stop ends that wait."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg2
import pytest
import yaml
from sqlalchemy import create_engine, func, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.helpers.run_coordination import make_worker_settings
from tests.integration.pipeline.test_run_waits_for_held_locks import write_settings
from tests.integration.pipeline.test_start_waits_for_held_locks import (
    _AT_ONCE,
    _STEPS,
    _at,
    _interrupted,
    _invoke,
    _replay_settings,
    _stop_by,
)
from tests.unit.engine.orchestrator.test_join_run_admission import (
    _JOIN_INPUTS,
    _SENTINEL_HASH,
    RUN_ID,
    _begin_run_with_leader,
    _worker_rows,
)
from tests.unit.engine.orchestrator.test_join_run_admission import _registered_graph_baseline as _registered_graph_baseline

from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape import held_locks
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import metadata, runs_table
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.engine.orchestrator import join_admission
from elspeth.engine.orchestrator.core import Orchestrator

pytestmark = pytest.mark.testcontainer

_HOLD_SECONDS = 3.0


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target() as url:
        yield url


def new_schema(postgres_url: str) -> str:
    schema = f"start_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    return make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)


@pytest.fixture
def database_url(postgres_url: str) -> str:
    return new_schema(postgres_url)


@pytest.fixture
def settings(tmp_path: Path, database_url: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    # In place of the shipped 5 s, so that a hold of three seconds outlasts many requests.
    monkeypatch.setattr(held_locks, "_SERVER_WAIT", "SET LOCAL lock_timeout = '200ms'")
    path = write_settings(tmp_path)
    config = yaml.safe_load(path.read_text())
    config["landscape"] = {"backend": "postgresql", "url": database_url}
    path.write_text(yaml.dump(config))
    return path


class _Holder:
    """Another session that has every table locked against writers and row locks. Readers go on."""

    def __init__(self, url: str) -> None:
        self._url = url
        self.taken = threading.Event()
        self.release = threading.Event()
        self._thread = threading.Thread(target=self._hold)

    def _hold(self) -> None:
        engine = create_engine(self._url)
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(f"LOCK TABLE {', '.join(sorted(metadata.tables))} IN EXCLUSIVE MODE")
                self.taken.set()
                self.release.wait(150)
        finally:
            engine.dispose()

    def take(self, seconds: float | None = None) -> None:
        self._thread.start()
        assert self.taken.wait(20)
        if seconds is not None:
            threading.Timer(seconds, self.release.set).start()

    def end(self) -> None:
        self.release.set()
        if self._thread.ident is not None:
            self._thread.join(30)
            assert not self._thread.is_alive()


def _runs(url: str) -> dict[str, str]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return dict(conn.execute(select(runs_table.c.run_id, runs_table.c.status)).tuples().all())
    finally:
        engine.dispose()


@pytest.mark.parametrize("step", _STEPS)
def test_a_replay_starts_after_a_lock_that_is_held_longer_than_its_limits(
    settings: Path, database_url: str, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    first = _invoke("run", settings=settings)
    assert first.exit_code == 0, first.output
    (source,) = _runs(database_url)
    holder = _Holder(database_url)
    try:
        with _at(monkeypatch, *_STEPS[step], lambda: holder.take(_HOLD_SECONDS)):
            result = _invoke("run", settings=_replay_settings(settings, source))
    finally:
        holder.end()
    assert result.exit_code == 0, result.output
    assert sorted(_runs(database_url).values()) == ["completed", "completed"]


@pytest.mark.parametrize("way", ["event", "ctrl-c"])
@pytest.mark.parametrize("step", ["stage", "pin", "check", "header"])
def test_a_stop_ends_the_wait_of_a_start_while_the_lock_is_still_held(
    settings: Path, database_url: str, monkeypatch: pytest.MonkeyPatch, step: str, way: str
) -> None:
    first = _invoke("run", settings=settings)
    assert first.exit_code == 0, first.output
    (source,) = _runs(database_url)
    replay = _replay_settings(settings, source)
    holder = _Holder(database_url)
    stop: list[Callable[[], None]] = []
    stopped: list[float] = []

    def ask() -> None:
        stopped.append(time.monotonic())
        stop[0]()

    def take() -> None:
        holder.take()
        threading.Timer(1.0, ask).start()

    try:
        with monkeypatch.context() as patch, _at(monkeypatch, *_STEPS[step], take):
            stop.append(_stop_by(way, patch))
            result = _invoke("run", settings=replay)
        ended = time.monotonic()
        assert not holder.release.is_set()
    finally:
        holder.end()
    assert result.exit_code == 3, (result.output, result.exception)
    assert ended - stopped[0] < _AT_ONCE
    assert "Stopped before the run started; nothing was written" in result.stdout
    assert _runs(database_url) == {source: "completed"}
    again = _invoke("run", settings=replay)
    assert again.exit_code == 0, again.output


@pytest.mark.parametrize("stopped", [False, True])
def test_a_resume_waits_for_the_seat_that_another_session_has_locked(
    settings: Path, tmp_path: Path, database_url: str, monkeypatch: pytest.MonkeyPatch, stopped: bool
) -> None:
    run_id = _interrupted(settings, lambda: _runs(database_url), monkeypatch)
    holder = _Holder(database_url)
    stop = _stop_by("event", monkeypatch)

    def take() -> None:
        holder.take(None if stopped else _HOLD_SECONDS)
        if stopped:
            threading.Timer(1.0, stop).start()

    try:
        with _at(monkeypatch, RunCoordinationRepository, "acquire_run_leadership", take):
            result = _invoke("resume", run_id, settings=settings)
    finally:
        holder.end()
    if stopped:
        assert result.exit_code == 3, (result.output, result.exception)
        assert "Stopped before the run was taken over; nothing was changed" in result.stdout
        assert _runs(database_url) == {run_id: "interrupted"}
        return
    assert result.exit_code == 0, result.output
    assert (tmp_path / "out.csv").read_text().splitlines() == ["id", "0", "1", "2"]


@pytest.mark.usefixtures("_registered_graph_baseline")
def test_a_join_waits_for_the_seat_that_another_session_has_locked(database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held_locks, "_SERVER_WAIT", "SET LOCAL lock_timeout = '200ms'")
    monkeypatch.setattr(join_admission, "RunPayloadPolicy", lambda: RunPayloadPolicy(operation_seconds=0.3))
    monkeypatch.setattr(join_admission, "resolve_config", lambda settings: {})
    monkeypatch.setattr(join_admission, "stable_hash", lambda config: _SENTINEL_HASH)
    holder = _Holder(database_url)
    with LandscapeDB.from_url(database_url) as db:
        _begin_run_with_leader(db)
        try:
            with _at(monkeypatch, RunCoordinationRepository, "admit_follower", lambda: holder.take(_HOLD_SECONDS)):
                Orchestrator(db).join_run(run_id=RUN_ID, settings=make_worker_settings(), **_JOIN_INPUTS)
        finally:
            holder.end()
        assert [row["status"] for row in _worker_rows(db) if row["role"] == "follower"] == ["active"]


@pytest.mark.usefixtures("_registered_graph_baseline")
@pytest.mark.parametrize("committed", [True, False], ids=["committed", "not-committed"])
def test_a_join_whose_commit_has_no_answer_is_not_asked_again(database_url: str, monkeypatch: pytest.MonkeyPatch, committed: bool) -> None:
    monkeypatch.setattr(join_admission, "resolve_config", lambda settings: {})
    monkeypatch.setattr(join_admission, "stable_hash", lambda config: _SENTINEL_HASH)
    asked: list[bool] = []
    lost: list[BaseException] = []
    admit = RunCoordinationRepository.admit_follower

    def counted(self: RunCoordinationRepository, **request: Any) -> WorkerMembershipToken:
        asked.append(True)
        return admit(self, **request)

    with LandscapeDB.from_url(database_url) as db:
        _begin_run_with_leader(db)
        commit = db.engine.dialect.do_commit

        def without_an_answer(raw: Any) -> None:
            if not asked or lost:
                commit(raw)
                return
            pid = raw.driver_connection.info.backend_pid
            if committed:
                commit(raw)
            admin = create_engine(database_url)
            try:
                with admin.begin() as conn:
                    assert conn.scalar(select(func.pg_terminate_backend(pid, 5000))) is True
            finally:
                admin.dispose()
            # The driver itself finds the closed connection and raises its own error.
            try:
                raw.cursor().execute("SELECT 1")
            except BaseException as exc:
                lost.append(exc)
                raise

        monkeypatch.setattr(db.engine.dialect, "do_commit", without_an_answer)
        monkeypatch.setattr(RunCoordinationRepository, "admit_follower", counted)
        with nullcontext() if committed else pytest.raises(PayloadCommitUnknown):
            Orchestrator(db).join_run(run_id=RUN_ID, settings=make_worker_settings(), **_JOIN_INPUTS)
        assert asked == [True]
        # The server's own last message, or only the closed connection where that message did not arrive.
        assert len(lost) == 1 and isinstance(lost[0], psycopg2.OperationalError)
        followers = [row["status"] for row in _worker_rows(db) if row["role"] == "follower"]
        assert followers == (["active"] if committed else [])


def test_a_start_waits_for_a_lock_that_is_held_longer_than_the_shipped_limits(
    settings: Path, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one hold in real time: no limit is shortened, and it is longer than the longest of them."""
    first = _invoke("run", settings=settings)
    assert first.exit_code == 0, first.output
    monkeypatch.setattr(held_locks, "_SERVER_WAIT", "SET LOCAL lock_timeout = '5000ms'")
    holder = _Holder(database_url)
    try:
        with _at(monkeypatch, *_STEPS["header"], lambda: holder.take(95)):
            result = _invoke("run", settings=settings)
    finally:
        holder.end()
    assert result.exit_code == 0, result.output
    assert list(_runs(database_url).values()) == ["completed", "completed"]
