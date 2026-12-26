"""On PostgreSQL too, a stop that finds a run waiting for a held lock ends it as with the lock free."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select, text, update
from sqlalchemy.exc import OperationalError
from tests.e2e.recovery.test_join_applies_settings_retry import a_running_run_with_one_ready_row
from tests.e2e.recovery.test_join_leaves_its_row_undecided_on_ctrl_c import _PROCESSING_YAML, one_ctrl_c_ends_a_join_that_waits
from tests.helpers.postgres_target import postgres_test_target
from tests.helpers.run_coordination import register_run_leader
from tests.integration.pipeline.test_a_cancelled_run_waits_for_held_locks import (
    _STOPPED_AT_THE_SECOND_ROW,
    APART,
    SAYS_WHAT_ARRIVES,
    CommandThatWaits,
    Stopped,
    shorten_payload_steps,
    stop_ends_as_with_the_lock_free,
    three_ctrl_c_end_the_command,
    two_ctrl_c_end_the_step,
    two_ctrl_c_end_the_wait,
)
from tests.integration.pipeline.test_a_stop_in_the_closing_writes import (
    a_second_ctrl_c_ends_the_wait_for_the_record,
    closing_command,
    exporting_command,
    interrupted_command,
    one_ctrl_c_ends_the_wait_of_an_export,
)
from tests.integration.pipeline.test_barrier_hold_payload import run_pipeline
from tests.integration.pipeline.test_run_waits_for_held_locks import _LIFT, _build_resumable
from tests.testcontainer.core.test_start_waits_for_held_locks_postgres import _Holder, new_schema
from tests.unit.core.landscape.test_run_coordination_liveness import RUN_ID, _seed_run

from elspeth.contracts import RunStatus
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, StopCause, mint_worker_id
from elspeth.core.landscape import held_locks, server_lock_waits
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.held_locks import LockStillHeld, LockWaitStopped, RunLockWaits
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_member_transaction
from elspeth.core.landscape.schema import runs_table
from elspeth.core.landscape.server_lock_waits import end_waits, longest_wait_of_run, name_sessions, waiting_sessions

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target() as url:
        yield url


@pytest.fixture
def audits(postgres_url: str) -> Iterator[Callable[[], tuple[str, LandscapeDB]]]:
    opened: list[LandscapeDB] = []

    def audit() -> tuple[str, LandscapeDB]:
        url = new_schema(postgres_url)
        opened.append(LandscapeDB(url))
        return url, opened[-1]

    yield audit
    for db in opened:
        db.close()


@pytest.mark.parametrize("cause", [StopCause.USER, StopCause.HOST])
@pytest.mark.parametrize("step", ["content", "record"])
def test_a_stopped_run_waits_for_the_release_and_then_decides_and_writes(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, cause: StopCause
) -> None:
    """The run asks again for the lock of a payload step. Its other writes wait inside the server."""
    shorten_payload_steps(monkeypatch)
    envs: list[dict[str, Any]] = []
    urls: list[str] = []
    for name in ("held", "free"):
        (tmp_path / name).mkdir()
        url, db = audits()
        urls.append(url)
        envs.append(_build_resumable(tmp_path / name, monkeypatch, _LIFT, db=db))
    stop_ends_as_with_the_lock_free(envs[0], envs[1], _Holder(urls[0]), monkeypatch, run_pipeline, step, cause)


@pytest.mark.parametrize("fault", ["lock held", "session ended"], ids=lambda fault: fault.replace(" ", "-"))
def test_a_write_that_asks_once_calls_only_a_held_lock_one(postgres_url: str, fault: str) -> None:
    """The lock limit of the server and a lost session both come as an OperationalError."""
    with LandscapeDB(new_schema(postgres_url)) as db:
        _seed_run(db.engine)
        leader = register_run_leader(
            RunCoordinationRepository(db.engine),
            run_id=RUN_ID,
            worker_id=mint_worker_id(RUN_ID),
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        )
        # A lock of the test's own: the fence holds locks on the rows of the run.
        lock = text("SELECT pg_advisory_xact_lock(1)")
        with (
            db.engine.begin() as other,
            pytest.raises(LockStillHeld if fault == "lock held" else OperationalError),
            fenced_member_transaction(db.engine, member_token=leader.membership, verb="probe", one_try=True) as conn,
        ):
            if fault == "lock held":
                other.execute(lock)
            else:
                other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": conn.scalar(text("SELECT pg_backend_pid()"))})
            conn.execute(lock)


@pytest.mark.parametrize("cause", [StopCause.USER, StopCause.HOST])
def test_a_stop_of_the_host_gives_a_lock_that_nobody_releases_its_time_and_a_users_cancel_waits_on(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: StopCause
) -> None:
    """The write waits inside the server, where it learns of no stop itself."""
    monkeypatch.setattr(held_locks, "_AFTER_A_STOP_SECONDS", 1.0)
    url, db = audits()
    holder = _Holder(url)
    run = Stopped(run_pipeline, _build_resumable(tmp_path, monkeypatch, _LIFT, db=db), monkeypatch, holder, cause)

    def stopped() -> None:
        threading.Timer(0.5, run.stop.set).start()
        if cause is StopCause.USER:
            threading.Timer(6.0, holder.release.set).start()

    started = time.monotonic()
    try:
        ended = run("record", stopped)
        assert holder.release.is_set() == (cause is StopCause.USER)
    finally:
        holder.end()
    assert isinstance(ended.__cause__, LockWaitStopped) == (cause is StopCause.HOST)
    assert time.monotonic() - started < 30


def test_a_stop_ends_only_waits_of_its_own_process_for_somebody_elses_lock(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two sessions of one process that wait for each other go on by themselves. Another worker of the run is somebody else."""
    url = new_schema(postgres_url)
    lock = text("SELECT pg_advisory_xact_lock(7)")
    with LandscapeDB(url) as run, LandscapeDB(url) as worker, LandscapeDB(url) as other:
        name = name_sessions(run.engine, "one-run")
        assert name is not None
        # A worker that was forked from this process.
        monkeypatch.setattr(server_lock_waits.os, "getpid", lambda: 7)
        workers = name_sessions(worker.engine, "one-run")
        assert workers is not None and workers != name
        assert workers[:-8] == name[:-8] == "elspeth:one-run:"
        for holder, seen in ((run, False), (worker, True), (other, True)):
            cut: list[BaseException] = []

            def wait(cut: list[BaseException] = cut) -> None:
                try:
                    with run.engine.begin() as conn:
                        conn.execute(lock)
                except OperationalError as exc:
                    cut.append(exc)

            waiter = threading.Thread(target=wait)
            with other.engine.connect() as look, holder.engine.begin() as held:
                held.execute(lock)
                waiter.start()
                deadline = time.monotonic() + 20
                while not look.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted")):
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                assert bool(waiting_sessions(look, name)) == seen
                # A user is told of locks that are not the run's own, whichever of its processes waits.
                assert (longest_wait_of_run(look, "one-run") is not None) == (holder is other)
                assert longest_wait_of_run(look, "one") is None
                assert end_waits(look, workers, at_least=0.0) == 0
                assert end_waits(look, name, at_least=60.0) == 0
                assert end_waits(look, name, at_least=0.0) == int(seen)
                if seen:
                    waiter.join(20)
            waiter.join(20)
            assert not waiter.is_alive()
            assert len(cut) == int(seen)


def test_a_wait_in_another_database_of_the_server_is_not_the_runs(postgres_url: str) -> None:
    """A copy of the audit database on the same server has the same run."""
    lock = text("SELECT pg_advisory_xact_lock(7)")
    copy = f"copy_{uuid4().hex}"
    copys_url = make_url(postgres_url).set(database=copy).render_as_string(hide_password=False)
    admin = create_engine(postgres_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {copy}"))
    try:
        with LandscapeDB(new_schema(postgres_url)) as run, LandscapeDB(copys_url) as other:
            name = name_sessions(run.engine, "one-run")
            assert name == name_sessions(other.engine, "one-run")
            holder = create_engine(other.engine.url)

            def wait() -> None:
                with other.engine.begin() as conn:
                    conn.execute(lock)

            waiter = threading.Thread(target=wait)
            with run.engine.connect() as look, holder.connect() as beside, holder.begin() as held:
                held.execute(lock)
                waiter.start()
                deadline = time.monotonic() + 20
                while not waiting_sessions(beside, name):
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                assert waiting_sessions(look, name) == frozenset()
                assert longest_wait_of_run(look, "one-run") is None
                assert end_waits(look, name, at_least=0.0) == 0
            waiter.join(20)
            holder.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE {copy} WITH (FORCE)"))
        admin.dispose()


def test_a_session_whose_naming_failed_is_named_at_its_next_use(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    named = text("SELECT current_setting('application_name')")
    with LandscapeDB(new_schema(postgres_url)) as db:
        with db.engine.connect() as conn:
            before = conn.scalar(named)
            session = conn.scalar(text("SELECT pg_backend_pid()"))
        wanted = name_sessions(db.engine, "a-run")
        with monkeypatch.context() as patch:
            patch.setattr(server_lock_waits, "_NAME_IT", "SELECT 1 / 0, %s")
            with db.engine.connect() as conn:
                assert conn.scalar(named) == before
        with db.engine.connect() as conn:
            assert (conn.scalar(named), conn.scalar(text("SELECT pg_backend_pid()"))) == (wanted, session)


def test_a_stop_ends_the_waits_of_a_run_that_uses_every_connection_it_may_have(postgres_url: str) -> None:
    url = new_schema(postgres_url)
    lock = text("SELECT pg_advisory_xact_lock(7)")
    ended: list[str] = []
    with LandscapeDB.from_url(url, pool_size=1, max_overflow=0, pool_timeout=1) as run, LandscapeDB(url) as other:
        stop = threading.Event()
        waits = RunLockWaits(run.engine, run_id="a-run", stop=None)

        def signalled() -> None:
            with other.engine.connect() as look:
                deadline = time.monotonic() + 20
                while not look.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted")) and time.monotonic() < deadline:
                    time.sleep(0.05)
            stop.set()
            ended.append(f"taken: {waits.second_signal()}")

        with waits.at_work(), waits.stopped_by(stop), other.engine.begin() as held:
            held.execute(lock)
            # Without an end of the wait the test would hang here.
            release = threading.Timer(15, held.rollback)
            release.start()
            aside = threading.Thread(target=signalled)
            aside.start()
            try:
                with run.engine.begin() as conn:
                    conn.execute(lock)
                ended.append("got the lock")
            except LockWaitStopped:
                ended.append("stopped")
            release.cancel()
            aside.join(20)
    assert sorted(ended) == ["stopped", "taken: True"]


def test_a_wait_of_a_session_that_lost_its_name_is_not_found_and_goes_on(postgres_url: str) -> None:
    """A connection proxy may drop the name. Then nothing is ended and nothing fails."""
    url = new_schema(postgres_url)
    lock = text("SELECT pg_advisory_xact_lock(7)")
    got: list[bool] = []
    with LandscapeDB(url) as run, LandscapeDB(url) as other:
        stop = threading.Event()
        waits = RunLockWaits(run.engine, run_id="a-run", stop=None)

        def wait() -> None:
            with run.engine.begin() as conn:
                conn.execute(text("SET LOCAL application_name = ''"))
                conn.execute(lock)
                got.append(True)

        waiter = threading.Thread(target=wait)
        with waits.at_work(), waits.stopped_by(stop):
            with other.engine.connect() as look, other.engine.begin() as held:
                held.execute(lock)
                waiter.start()
                deadline = time.monotonic() + 20
                while not look.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted")):
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                stop.set()
                assert not waits.second_signal()
                assert not waits.gave_up
                assert not got
            waiter.join(20)
    assert got == [True]


def test_sessions_get_the_name_of_the_run_that_begins_after_they_were_opened(postgres_url: str) -> None:
    named = text("SELECT current_setting('application_name')")
    url = make_url(new_schema(postgres_url)).update_query_dict({"application_name": "the operator's"}).render_as_string(hide_password=False)
    with LandscapeDB(url) as db:
        with db.engine.connect() as conn:
            session = conn.scalar(text("SELECT pg_backend_pid()"))
            assert conn.scalar(named) == "the operator's"
        for run_id, name in (("a-run", "elspeth:a-run:"), ("b" * 80, f"elspeth:{'b' * 33}-"), ("r:ü", "elspeth:r__-")):
            with RunLockWaits(db.engine, run_id=run_id, stop=None).at_work(), db.engine.connect() as conn, db.engine.connect() as further:
                if run_id == "a-run":
                    assert conn.scalar(text("SELECT pg_backend_pid()")) == session
                given = conn.scalar(named)
                assert given == further.scalar(named)
                assert given.startswith(name) and given.count(":") == 2 and len(given) <= 63
                conn.rollback()
                assert conn.scalar(named) == given


def _waits_in_the_server(db: LandscapeDB) -> bool:
    with db.engine.connect() as conn:
        return bool(conn.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted")))


@pytest.mark.timeout(180)
def test_one_ctrl_c_ends_a_join_that_waits_inside_the_server_and_no_other_worker_of_the_run(
    postgres_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = new_schema(postgres_url)
    monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", url)
    monkeypatch.setenv("ELSPETH_LANDSCAPE__BACKEND", "postgresql")
    joinable = a_running_run_with_one_ready_row(tmp_path, _PROCESSING_YAML)
    db, holder = joinable.db, _Holder(url)
    leaders_name = name_sessions(db.engine, joinable.run_id)
    assert leaders_name is not None
    ended: list[str] = []

    def leaders_write() -> None:
        with db.engine.begin() as conn:
            conn.execute(update(runs_table).values(status=runs_table.c.status))
        ended.append("released" if holder.release.is_set() else "cut")

    leader = threading.Thread(target=leaders_write)

    def both_wait(_said: str) -> bool:
        if holder.taken.is_set() and leader.ident is None:
            leader.start()
        with db.engine.connect() as conn:
            waiting = conn.scalars(
                text("SELECT DISTINCT a.application_name FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid WHERE NOT l.granted")
            ).all()
        return len(waiting) == 2 and all(name.startswith(f"elspeth:{joinable.run_id}:") for name in waiting)

    def still_waits() -> None:
        with db.engine.connect() as conn:
            assert waiting_sessions(conn, leaders_name)

    try:
        one_ctrl_c_ends_a_join_that_waits(tmp_path, joinable, holder, both_wait, while_held=still_waits)
        leader.join(20)
        assert ended == ["released"]
    finally:
        holder.end()
        joinable.db.close()


@pytest.mark.timeout(180)
def test_one_ctrl_c_ends_a_join_whose_heartbeat_alone_waits_inside_the_server(
    postgres_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = new_schema(postgres_url)
    monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", url)
    monkeypatch.setenv("ELSPETH_LANDSCAPE__BACKEND", "postgresql")
    joinable = a_running_run_with_one_ready_row(tmp_path, _PROCESSING_YAML)
    holder = _Holder(url)
    try:
        one_ctrl_c_ends_a_join_that_waits(tmp_path, joinable, holder, lambda _said: _waits_in_the_server(joinable.db), in_the_step=True)
    finally:
        holder.end()
        joinable.db.close()


@pytest.mark.timeout(180)
def test_a_wait_of_the_heartbeat_alone_inside_the_server_does_not_take_the_second_ctrl_c(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path
) -> None:
    url, db = audits()
    holder = _Holder(url)

    def status() -> list[str]:
        with db.engine.connect() as conn:
            return list(conn.scalars(select(runs_table.c.status)))

    with CommandThatWaits(tmp_path, holder, landscape={"backend": "postgresql", "url": url}) as command:
        command.waits(lambda: _waits_in_the_server(db), in_the_step=True)
        two_ctrl_c_end_the_step(command, holder, status)


@pytest.mark.parametrize("waiter", ["main thread", "another thread"])
def test_only_a_wait_of_the_main_thread_inside_the_server_takes_the_second_signal(postgres_url: str, waiter: str) -> None:
    """Both end. The sessions were used by the other thread before, as those of a pool are."""
    url = new_schema(postgres_url)
    lock = text("SELECT pg_advisory_xact_lock(7)")
    answers: list[bool] = []
    ended: list[str] = []
    with LandscapeDB(url) as run, LandscapeDB(url) as other:
        stop = threading.Event()
        waits = RunLockWaits(run.engine, run_id="a-run", stop=None)

        def use(times: int) -> None:
            for _ in range(times):
                with run.engine.connect() as conn:
                    conn.scalar(text("SELECT 1"))

        def wait() -> None:
            use(1)
            try:
                with run.engine.begin() as conn:
                    conn.execute(lock)
                ended.append("got the lock")
            except LockWaitStopped:
                ended.append("stopped")

        def signalled() -> None:
            use(1)
            with other.engine.connect() as look:
                deadline = time.monotonic() + 20
                while not look.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted")):
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
            stop.set()
            answers.append(waits.second_signal())

        with waits.at_work(), waits.stopped_by(stop), other.engine.begin() as held:
            held.execute(lock)
            aside = threading.Thread(target=signalled if waiter == "main thread" else wait)
            aside.start()
            (wait if waiter == "main thread" else signalled)()
            aside.join(20)
    assert (answers, ended) == ([waiter == "main thread"], ["stopped"])


def test_a_command_says_that_it_waits_inside_the_server_and_goes_on(audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path) -> None:
    url, db = audits()
    holder = _Holder(url)
    with CommandThatWaits(tmp_path, holder, landscape={"backend": "postgresql", "url": url}) as command:
        command.waits(lambda: "The run is waiting for a lock in the Landscape database, which another writer holds" in command.said)
        assert _waits_in_the_server(db)
        time.sleep(12)
        # Said once, and not again at each look.
        assert command.said.count("The run is waiting for") == 1
        holder.end()
        command.process.wait(60)
    with db.engine.connect() as conn:
        assert conn.scalar(select(runs_table.c.status)) == RunStatus.COMPLETED.value


@pytest.mark.parametrize("apart", [0.2, 6.0])
@pytest.mark.parametrize("released", [False, True], ids=["held", "released"])
def test_a_second_ctrl_c_ends_the_wait_of_a_command_inside_the_server(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path, apart: float, released: bool
) -> None:
    url, db = audits()
    holder = _Holder(url)

    def status() -> list[str]:
        with db.engine.connect() as conn:
            return list(conn.scalars(select(runs_table.c.status)))

    with CommandThatWaits(tmp_path, holder, landscape={"backend": "postgresql", "url": url}) as command:
        command.waits(lambda: _waits_in_the_server(db))
        two_ctrl_c_end_the_wait(command, holder, status, apart=apart, released=released)


@APART
def test_a_third_ctrl_c_ends_a_command_that_waits_inside_the_server(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path, apart: float
) -> None:
    url, db = audits()
    holder = _Holder(url)

    def status() -> list[str]:
        with db.engine.connect() as conn:
            return list(conn.scalars(select(runs_table.c.status)))

    script = SAYS_WHAT_ARRIVES + _STOPPED_AT_THE_SECOND_ROW
    with CommandThatWaits(tmp_path, holder, landscape={"backend": "postgresql", "url": url}, script=script) as command:
        command.waits(lambda: _waits_in_the_server(db))
        three_ctrl_c_end_the_command(command, holder, status, apart=apart)


@pytest.mark.parametrize("released", [False, True], ids=["held", "released"])
def test_a_stop_in_the_last_write_of_a_command_inside_the_server_follows_the_same_rules(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path, released: bool
) -> None:
    """One Ctrl-C leaves the run its end if the lock is released in time. A second one ends the wait."""
    url, db = audits()
    holder = _Holder(url)

    def status() -> list[str]:
        with db.engine.connect() as conn:
            return list(conn.scalars(select(runs_table.c.status)))

    with closing_command(tmp_path, holder, landscape={"backend": "postgresql", "url": url}) as command:
        command.waits(lambda: _waits_in_the_server(db))
        if not released:
            two_ctrl_c_end_the_wait(command, holder, status, apart=1.0, released=False)
            return
        command.press(1, apart=0)
        time.sleep(3)
        assert command.process.poll() is None, command.said
        holder.release.set()
        assert command.process.wait(30) == 0, command.said
        assert status() == [RunStatus.COMPLETED.value]


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
def test_a_second_ctrl_c_ends_the_wait_of_a_command_that_records_the_first(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path, driver: str
) -> None:
    """psycopg2 does not notice an interrupt while the server lets it wait."""
    url, db = audits()
    holder = _Holder(url)

    def status() -> list[str]:
        with db.engine.connect() as conn:
            return list(conn.scalars(select(runs_table.c.status)))

    commands_url = make_url(url).set(drivername=f"postgresql+{driver}").render_as_string(hide_password=False)
    with interrupted_command(tmp_path, holder, landscape={"backend": "postgresql", "url": commands_url}) as command:
        command.waits(lambda: _waits_in_the_server(db))
        a_second_ctrl_c_ends_the_wait_for_the_record(command, holder, status)


def test_one_ctrl_c_ends_an_export_that_waits_inside_the_server(audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path) -> None:
    url, db = audits()
    holder = _Holder(url)
    with exporting_command(tmp_path, holder, landscape={"backend": "postgresql", "url": url}) as command:
        one_ctrl_c_ends_the_wait_of_an_export(command, tmp_path, holder, lambda: _waits_in_the_server(db))
    with db.engine.connect() as conn:
        assert list(conn.scalars(select(runs_table.c.status))) == [RunStatus.COMPLETED.value]
