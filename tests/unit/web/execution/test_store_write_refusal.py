"""The store's driver decides whether a failed write waits for repair."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.unanswered import store_deferral_reason, store_unanswered_reason, watch_engine_errors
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


def test_a_write_refusal_must_belong_to_the_audit_engine_and_cannot_override_damage(tmp_path: Path) -> None:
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
        damage = AuditIntegrityError("damaged record")
        assert store_deferral_reason(ExceptionGroup("both", [recorded, damage])) is None
        recorded.__context__ = damage
        assert store_deferral_reason(recorded) is None
    finally:
        engine.dispose()
