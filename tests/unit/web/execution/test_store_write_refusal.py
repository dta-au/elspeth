"""The store's driver decides whether a failed write waits for repair."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.contracts.coordination import StoreUnansweredPolicy
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.unanswered import setup_store_origin, store_deferral_reason, store_unanswered_reason, watch_engine_errors
from elspeth.engine.orchestrator.unanswered_ending import leaves_run_for_successor
from elspeth.web.landscape_access import audit_store_did_not_answer, store_refuses_writes


@pytest.mark.parametrize(
    "code",
    [
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_READONLY_RECOVERY,
        sqlite3.SQLITE_READONLY_CANTLOCK,
        sqlite3.SQLITE_READONLY_ROLLBACK,
        sqlite3.SQLITE_READONLY_CANTINIT,
        sqlite3.SQLITE_READONLY_DIRECTORY,
    ],
)
def test_only_known_write_refusals_defer_a_run(code: int) -> None:
    engine = create_engine("sqlite://")
    driver = sqlite3.OperationalError("unrelated text")
    driver.sqlite_errorcode = code
    failure = OperationalError(None, None, driver)
    wrapped = LandscapeRecordError("recording failed")
    wrapped.__cause__ = failure
    assert store_refuses_writes(failure, engine)
    assert store_refuses_writes(wrapped, engine)
    assert not audit_store_did_not_answer(wrapped, engine)
    assert not store_refuses_writes(failure, create_engine("postgresql+psycopg://"))
    for other in (
        sqlite3.SQLITE_READONLY_DBMOVED,
        sqlite3.SQLITE_READONLY | (7 << 8),
        sqlite3.SQLITE_FULL | (1 << 8),
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
        sqlite3.SQLITE_SCHEMA,
        sqlite3.SQLITE_AUTH,
        None,
    ):
        neighbour = sqlite3.OperationalError("database or disk is full")
        if other is not None:
            neighbour.sqlite_errorcode = other
        assert not store_refuses_writes(OperationalError(None, None, neighbour), engine)


def test_a_write_refusal_must_belong_to_the_audit_engine_and_cannot_override_damage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("CREATE TABLE kept (value)")
            connection.exec_driver_sql("PRAGMA query_only = ON")
            with pytest.raises(OperationalError) as untracked:
                connection.exec_driver_sql("INSERT INTO kept VALUES (1)")
        watch_engine_errors(engine)
        with engine.connect() as connection, pytest.raises(OperationalError) as tracked:
            connection.exec_driver_sql("PRAGMA query_only = ON")
            connection.exec_driver_sql("INSERT INTO kept VALUES (1)")
        assert store_deferral_reason(untracked.value) is None
        assert store_deferral_reason(tracked.value) == "write_refused"
        assert store_unanswered_reason(tracked.value) is None
        recorded = LandscapeRecordError("record failed")
        recorded.__cause__ = tracked.value
        assert store_deferral_reason(recorded) == "write_refused"
        pool = PoolTimeoutError()
        assert store_deferral_reason(ExceptionGroup("both", [pool, tracked.value])) == "write_refused"
        assert store_deferral_reason(ExceptionGroup("both", [pool, recorded])) == "write_refused"
        pool.__context__ = recorded
        assert store_deferral_reason(pool) == "write_refused"
        assert store_unanswered_reason(pool) is None
        caplog.clear()
        assert leaves_run_for_successor(
            StoreUnansweredPolicy.LEAVE, recorded, {"input": "exhausted"}, run_id="held", heartbeat_failure=tracked.value
        )
        assert not caplog.records
        damage = AuditIntegrityError("damaged record")
        assert not leaves_run_for_successor(
            StoreUnansweredPolicy.LEAVE, recorded, {"input": "exhausted"}, run_id="held", heartbeat_failure=damage
        )
        assert store_deferral_reason(ExceptionGroup("both", [recorded, damage])) is None
        recorded.__context__ = damage
        assert store_deferral_reason(recorded) is None
    finally:
        engine.dispose()


@pytest.mark.parametrize("encrypted", [False, True])
def test_inspection_keeps_origin_even_on_failed_connect(tmp_path: Path, encrypted: bool) -> None:
    if encrypted:
        pytest.importorskip("sqlcipher3")
    url = f"sqlite:///{tmp_path}/missing/audit.db"
    with LandscapeDB.sqlite_inspection_engine(url, passphrase="fixture" if encrypted else None) as engine:
        with pytest.raises(DBAPIError) as caught:
            engine.connect()
        assert setup_store_origin(caught.value) is engine
        assert audit_store_did_not_answer(caught.value, engine)


@pytest.mark.parametrize("encrypted", [False, True])
def test_only_watched_engines_defer_io_and_never_repeat_a_sink(tmp_path: Path, encrypted: bool) -> None:
    driver = pytest.importorskip("sqlcipher3") if encrypted else sqlite3
    with LandscapeDB.from_url(f"sqlite:///{tmp_path}/audit.db", passphrase="fixture" if encrypted else None) as db:
        engine = db.engine
        code = sqlite3.SQLITE_BUSY

        def fail(cursor: object, statement: str, *args: object) -> None:
            if statement != "SELECT 1":
                return
            error = driver.OperationalError("statement failed")
            error.sqlite_errorcode = code
            raise error

        with engine.connect() as connection:
            event.listen(engine, "do_execute", fail)
            try:
                with pytest.raises(DBAPIError) as busy:
                    connection.exec_driver_sql("SELECT 1")
                assert setup_store_origin(busy.value) is engine
                assert store_deferral_reason(busy.value) is None
                watch_engine_errors(engine)
                for code in (sqlite3.SQLITE_IOERR_WRITE, sqlite3.SQLITE_IOERR_SHMSIZE):
                    with pytest.raises(DBAPIError) as lost:
                        connection.exec_driver_sql("SELECT 1")
                    assert lost.value.orig.sqlite_errorcode == code
                    assert store_deferral_reason(lost.value) == "storage_away"
                    assert store_unanswered_reason(lost.value) is None
                    assert store_unanswered_reason(ExceptionGroup("both", [PoolTimeoutError(), lost.value])) is None
            finally:
                event.remove(engine, "do_execute", fail)
