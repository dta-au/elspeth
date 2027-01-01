"""A short PostgreSQL stall must not end a payload acquisition."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Engine, create_engine, event, func, make_url, select, text
from sqlalchemy.exc import DBAPIError, OperationalError
from tests.fixtures.payload_files import _DATA, _KEY
from tests.helpers.payload_arbitration import limits
from tests.helpers.payload_waits import Counts, first_call_fails, hold_database, record_counts, shipped_store
from tests.helpers.postgres_target import postgres_test_target, provisioned_postgres_url
from tests.unit.core.payload_ledger.test_phase_retry import PhaseRetryCases, _store, expected, read, register, registered, save, write_file

from elspeth.contracts.payload_policy import ArbitrationLimits, OperationDeadline
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.held_locks import LockWaitStopped, RunLockWaits
from elspeth.core.landscape.refused_sessions import report_refused_sessions
from elspeth.core.landscape.schema import payload_uses_table
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger import store as module
from elspeth.core.payload_ledger.arbitration import PayloadContentionError
from elspeth.core.payload_ledger.store import LedgerStore

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"retry_{uuid4().hex}"
    creator = create_engine(postgres_url)
    try:
        with creator.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        creator.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


@pytest.fixture
def counts(monkeypatch: pytest.MonkeyPatch) -> Counts:
    return record_counts(monkeypatch)


@pytest.fixture
def admin(postgres_url: str) -> Iterator[Engine]:
    engine = create_engine(postgres_url, isolation_level="AUTOCOMMIT")
    try:
        yield engine
    finally:
        engine.dispose()


def _pid(conn: Connection) -> int:
    return int(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())


def _terminate(admin: Engine, pid: int) -> None:
    with admin.connect() as conn:
        assert conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar_one() is True


def _with_limits(db: LandscapeDB, path: Path, budget: ArbitrationLimits) -> LedgerStore:
    store = _store(db, path)
    return replace(store, policy=replace(store.policy, limits=budget))


class TestPostgresPhaseRetry(PhaseRetryCases):
    def test_backend_terminated_before_commit_repeats_the_phase_on_a_new_session(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, admin: Engine
    ) -> None:
        store = _store(ledger_db, tmp_path)
        pids: list[int] = []

        def lose_session(conn: Connection) -> None:
            _terminate(admin, pids[0])
            conn.exec_driver_sql("SELECT 1")

        def observed(original: Callable[..., Any]) -> Callable[..., Any]:
            run, _ = first_call_fails(original, lose_session)

            def record(conn: Connection, *args: Any, **kwargs: Any) -> Any:
                pids.append(_pid(conn))
                return run(conn, *args, **kwargs)

            return record

        target, original, phase = "write_uses_on", module.write_uses_on, "settle"
        with patch.object(module, target, side_effect=observed(original)):
            register(store, _DATA, deadline=monotonic() + 20)
        assert len(pids) == 2 and pids[0] != pids[1]
        assert registered(store) == expected(store)
        assert read(store) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": phase, "reason": "disconnect"}]
        assert counts.exhausted.added == []

    def test_backend_terminated_during_a_confirmation_read_repeats_the_read(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, admin: Engine
    ) -> None:
        store = _store(ledger_db, tmp_path)
        matches = module.recorded_on
        pids: list[int] = []

        def lose_first_read(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            pids.append(_pid(conn))
            if len(pids) == 1:
                _terminate(admin, pids[0])
            return matches(conn, *args, **kwargs)

        with (
            patch.object(module, "recorded_on", side_effect=lose_first_read),
            patch.object(module, "write_uses_on", wraps=module.write_uses_on) as claim,
        ):
            register(store, _DATA, deadline=monotonic() + 20)
        assert claim.call_count == 1
        assert len(pids) == 2 and pids[0] != pids[1]
        assert registered(store) == expected(store)
        assert read(store) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "confirmation", "reason": "disconnect"}]

    def test_a_refused_reconnect_after_a_lost_session_is_outlived(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, admin: Engine
    ) -> None:
        """A server that restarts ends the session and refuses the next one for a while."""
        store = _store(ledger_db, tmp_path)
        pids: list[int] = []
        refusals: list[BaseException] = []

        def lose_session(conn: Connection) -> None:
            pids.append(_pid(conn))
            _terminate(admin, pids[0])
            conn.exec_driver_sql("SELECT 1")

        def refuse_once(dialect: Any, record: Any, cargs: Any, cparams: Any) -> None:
            if pids and not refusals:
                import psycopg

                try:
                    # Nothing listens here, so the driver reports a refusal of its own making.
                    psycopg.connect(host="127.0.0.1", port=1, dbname="ledger", user="user", connect_timeout=3)
                except psycopg.OperationalError as refusal:
                    refusals.append(refusal)
                    raise

        claim, claims = first_call_fails(module.write_uses_on, lose_session)
        event.listen(ledger_db.engine, "do_connect", refuse_once)
        try:
            with patch.object(module, "write_uses_on", side_effect=claim):
                register(store, _DATA, deadline=monotonic() + 20)
        finally:
            event.remove(ledger_db.engine, "do_connect", refuse_once)
        assert len(refusals) == 1 and len(claims) == 2
        assert registered(store) == expected(store)
        assert read(store) == _DATA
        assert (
            counts.waits.added
            == counts.retries.added
            == [
                {"phase": "settle", "reason": "disconnect"},
                {"phase": "settle", "reason": "connect"},
            ]
        )

    @pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
    @pytest.mark.parametrize("wrong", ["password", "database", "username"])
    def test_a_refused_credential_or_database_is_not_a_wait(self, postgres_url: str, wrong: str, driver: str) -> None:
        url = make_url(postgres_url).set(drivername=f"postgresql+{driver}", **{wrong: f"no_such_{uuid4().hex}"})
        engine = create_engine(url)
        report_refused_sessions(engine)
        try:
            with pytest.raises(OperationalError) as failure:
                engine.connect()
        finally:
            engine.dispose()
        if driver == "psycopg":
            assert failure.value.orig.pgconn.used_password is True
        assert arbitration.transient_reason(failure.value, engine) is None

    def test_idle_session_ended_by_the_server_repeats_the_phase(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _with_limits(ledger_db, tmp_path, replace(limits(), idle_timeout_ms=200))

        def stall(conn: Connection) -> None:
            sleep(0.8)
            conn.exec_driver_sql("SELECT 1")

        claim, claims = first_call_fails(module.write_uses_on, stall)
        with patch.object(module, "write_uses_on", side_effect=claim):
            register(store, _DATA, deadline=monotonic() + 20)
        assert len(claims) == 2
        assert registered(store) == expected(store)
        assert read(store) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "settle", "reason": "idle_timeout"}]

    def test_statement_limit_repeats_the_phase(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _with_limits(ledger_db, tmp_path, replace(limits(), statement_timeout_ms=300))

        def slow_statement(conn: Connection) -> None:
            conn.exec_driver_sql("SELECT pg_sleep(3)")

        claim, claims = first_call_fails(module.write_uses_on, slow_statement)
        with patch.object(module, "write_uses_on", side_effect=claim):
            register(store, _DATA, deadline=monotonic() + 20)
        assert len(claims) == 2
        assert read(store) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "settle", "reason": "statement_timeout"}]

    def test_a_statement_at_work_is_repeated_with_twice_the_limit_until_it_fits(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, caplog: pytest.LogCaptureFixture
    ) -> None:
        base = replace(limits(), statement_timeout_ms=300)
        store = _with_limits(ledger_db, tmp_path, base)
        target, original, phase = "write_uses_on", module.write_uses_on, "settle"
        allowed: list[str] = []

        def slow(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            allowed.append(conn.exec_driver_sql("SHOW statement_timeout").scalar_one())
            assert len(allowed) < 10, "repeated without a longer limit"
            result = original(conn, *args, **kwargs)
            conn.exec_driver_sql("SELECT pg_sleep(0.9)")
            return result

        fact = write_file(store, _DATA)
        # Three attempts of 0.3, 0.6 and 0.9 s, with 0.5 s for everything that is not work.
        with caplog.at_level("WARNING", logger=arbitration.__name__), patch.object(module, target, side_effect=slow):
            save(store, fact, deadline=OperationDeadline(monotonic() + 0.5))
        assert allowed == ["300ms", "600ms", "1200ms"]
        messages = [record.getMessage() for record in caplog.records if record.name == arbitration.__name__]
        assert len(messages) == 2
        assert all(f"{phase} step" in message for message in messages)
        assert "limit of 0.3 s" in messages[0] and "now has 0.6 s" in messages[0]
        assert "limit of 0.6 s" in messages[1] and "now has 1.2 s" in messages[1]
        # Nothing of the attempts that were cut off is left, in the tables or in the folder.
        assert registered(store) == expected(store)
        with ledger_db.connection() as conn:
            assert conn.scalar(select(func.count()).select_from(payload_uses_table)) == 1
        assert read(store) == _DATA
        assert [path.name for path in store.binding.root.rglob("*") if path.is_file() and _KEY in path.name] == [_KEY]
        assert counts.waits.added == counts.retries.added == [{"phase": phase, "reason": "statement_timeout"}] * 2

        # The next operation starts with the ordinary limit again.
        allowed.clear()
        fact = write_file(store, b"next")
        with patch.object(module, target, side_effect=slow):
            save(store, fact, deadline=OperationDeadline(monotonic() + 0.5))
        assert allowed[0] == "300ms"

    @pytest.mark.timing_sensitive
    def test_a_stop_ends_the_repeats_when_the_running_statement_ends(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _with_limits(ledger_db, tmp_path, replace(limits(), statement_timeout_ms=300))
        stop = Event()
        original = module.write_uses_on
        claims: list[Connection] = []

        def endless(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            claims.append(conn)
            assert len(claims) < 5, "repeated after the stop"
            original(conn, *args, **kwargs)
            if len(claims) == 2:
                stop.set()
            conn.exec_driver_sql("SELECT pg_sleep(30)")

        started = monotonic()
        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop).at_work(),
            patch.object(module, "write_uses_on", side_effect=endless),
            pytest.raises(LockWaitStopped),
        ):
            register(store, _DATA, deadline=OperationDeadline(started + 20))
        assert len(claims) == 2 and monotonic() - started < 5
        assert registered(store) == set()

    @pytest.mark.parametrize("at_work", [True, False])
    def test_long_attempts_that_each_end_in_a_deadlock_come_to_an_end(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, at_work: bool
    ) -> None:
        store = _store(ledger_db, tmp_path)
        original = module.write_uses_on
        claims: list[Connection] = []

        def loses(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            claims.append(conn)
            assert len(claims) < 20, "repeated without a limit"
            original(conn, *args, **kwargs)
            sleep(0.5)
            conn.exec_driver_sql("DO $$ BEGIN RAISE EXCEPTION 'chosen as the victim' USING ERRCODE = '40P01'; END $$")

        fact = write_file(store, _DATA)
        deadline = OperationDeadline(monotonic() + 2.0)
        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=None).at_work() if at_work else nullcontext(),
            patch.object(module, "write_uses_on", side_effect=loses),
            pytest.raises(PayloadContentionError) as failure,
        ):
            save(store, fact, deadline=deadline)
        assert "elspeth resume" in failure.value.__notes__[0] and "last wait was: deadlock" in failure.value.__notes__[0]
        # The first eight losses of a run at work are free. Then both use the budget up.
        assert 2 <= len(claims) - (8 if at_work else 0) <= 4
        assert registered(store) == set()
        assert counts.exhausted.added == [{"phase": "settle", "reason": "deadlock"}]

    def test_statement_cancelled_by_a_user_is_not_repeated(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, admin: Engine
    ) -> None:
        store = _store(ledger_db, tmp_path)

        def cancelled(conn: Connection) -> None:
            pid = _pid(conn)

            def cancel() -> None:
                waiting = text("SELECT state = 'active' AND query LIKE '%pg_sleep%' FROM pg_stat_activity WHERE pid = :pid")
                with admin.connect() as other:
                    while not other.execute(waiting, {"pid": pid}).scalar_one():
                        sleep(0.01)
                    assert other.execute(text("SELECT pg_cancel_backend(:pid)"), {"pid": pid}).scalar_one() is True

            with ThreadPoolExecutor(max_workers=1) as pool:
                canceller = pool.submit(cancel)
                try:
                    conn.exec_driver_sql("SELECT pg_sleep(1.5)")
                finally:
                    canceller.result()

        claim, claims = first_call_fails(module.write_uses_on, cancelled)
        with patch.object(module, "write_uses_on", side_effect=claim), pytest.raises(DBAPIError) as failure:
            register(store, _DATA, deadline=monotonic() + 20)
        assert failure.value.orig.diag.sqlstate == "57014"
        assert arbitration.transient_reason(failure.value, ledger_db.engine) is None
        assert len(claims) == 1
        assert registered(store) == set()
        assert counts.nothing()

    def test_each_repeat_after_a_lock_wait_uses_a_new_session(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        discarded: list[object] = []

        def invalidated(dbapi_connection: object, record: object, exception: object) -> None:
            discarded.append(exception)

        release = Event()
        event.listen(ledger_db.engine, "invalidate", invalidated)
        try:
            with hold_database(ledger_db, release), ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(lambda: (sleep(0.6), release.set()))
                register(store, _DATA, deadline=monotonic() + 20)
        finally:
            event.remove(ledger_db.engine, "invalidate", invalidated)
        assert read(store) == _DATA
        waits = Counts.of(counts.waits, phase="settle", reason="lock")
        assert waits >= 1 and len(discarded) == waits


class TestPostgresShippedLimits:
    def test_a_three_second_namespace_hold_does_not_end_a_claim(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, policy = shipped_store(ledger_db, tmp_path)
        release = Event()
        with hold_database(ledger_db, release), ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: (sleep(3), release.set()))
            register(store, _DATA, deadline=policy.deadline())
        assert read(store) == _DATA

    def test_a_client_stalled_inside_a_claim_does_not_end_it(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, policy = shipped_store(ledger_db, tmp_path)

        def stall(conn: Connection) -> None:
            sleep(3.5)
            conn.exec_driver_sql("SELECT 1")

        claim, claims = first_call_fails(module.write_uses_on, stall)
        with patch.object(module, "write_uses_on", side_effect=claim):
            register(store, _DATA, deadline=policy.deadline())
        assert len(claims) == 1
        assert read(store) == _DATA


class TestPostgresServerRestart:
    def test_a_claim_outlives_a_server_that_restarts_under_it(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, admin: Engine
    ) -> None:
        """A real restart: the server ends every session, recovers and refuses new sessions meanwhile."""
        if provisioned_postgres_url() is not None:
            pytest.fail("restarts the server through COPY TO PROGRAM, which a provisioned server does not grant")
        store = _store(ledger_db, tmp_path)
        refusals: list[BaseException] = []

        def crash_the_server(conn: Connection) -> None:
            # A backend that dies by SIGKILL makes the server end all sessions and restart through recovery.
            with admin.connect() as other:
                other.exec_driver_sql(f"COPY (SELECT 1) TO PROGRAM 'kill -9 {_pid(conn)}'")
            # The next statement on the dead session fails and ends this attempt.
            for _ in range(2000):
                conn.exec_driver_sql("SELECT 1")
                sleep(0.01)
            pytest.fail("the session survived the crash")

        claim, claims = first_call_fails(module.write_uses_on, crash_the_server)
        connect = ledger_db.engine.dialect.connect

        def counted_connect(*args: Any, **kwargs: Any) -> Any:
            try:
                return connect(*args, **kwargs)
            except BaseException as refusal:
                refusals.append(refusal)
                raise

        with patch.object(module, "write_uses_on", side_effect=claim), patch.object(ledger_db.engine.dialect, "connect", counted_connect):
            # Longer than the shipped 30 s: how long this server recovers depends on the load of the machine.
            register(store, _DATA, deadline=monotonic() + 300)
        admin.dispose()
        assert len(claims) == 2
        assert registered(store) == expected(store)
        assert read(store) == _DATA
        reasons = [item["reason"] for item in counts.waits.added]
        assert reasons[0] == "disconnect" and set(reasons) <= {"disconnect", "connect"}
        # Each refused new session was counted as a wait, and none ended the acquisition.
        assert reasons.count("connect") == len(refusals)
        assert counts.exhausted.added == []
        print(f"refused sessions during the restart: {len(refusals)}")
