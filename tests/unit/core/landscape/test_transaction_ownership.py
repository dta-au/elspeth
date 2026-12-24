"""A bound payload entry must check its own active transaction before checkout."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import pytest
from sqlalchemy import Connection, Engine, event, update
from sqlalchemy.exc import DatabaseError, IntegrityError, TimeoutError
from sqlalchemy.pool import StaticPool

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.journal import JournalRecord, LandscapeJournal
from elspeth.core.landscape.schema import calls_table
from elspeth.core.landscape.transaction_ownership import _transactions, require_no_active_transaction
from elspeth.core.payload_ledger.liveness import NestedAcquisitionError


def _refused(engine: Engine) -> None:
    with pytest.raises(NestedAcquisitionError):
        require_no_active_transaction(engine)


class TransactionOwnershipCases:
    """These transaction lifecycle cases also run on a real PostgreSQL connection."""

    def test_admission_retires_closed_handles_even_when_the_caller_retains_them(self, db: LandscapeDB) -> None:
        retained = []
        with db.engine.connect() as reusable:
            for _ in range(16):
                with db.engine.begin() as connection:
                    retained.append(connection)
                require_no_active_transaction(db.engine)
            assert all(connection.closed for connection in retained)
            assert _transactions.connections.isdisjoint(retained)
            with reusable.begin():
                _refused(db.engine)

    def test_execution_options_share_ownership_with_parent(self, db: LandscapeDB) -> None:
        alias = db.engine.execution_options(logging_token="child").execution_options(logging_token="grandchild")
        assert alias is not db.engine and alias.pool is db.engine.pool
        with alias.connect() as connection, connection.begin():
            _refused(db.engine)
            _refused(alias)
        require_no_active_transaction(db.engine)
        with db.engine.begin():
            _refused(alias)
        require_no_active_transaction(alias)

    def test_idle_connection_can_change_workers_between_transactions(self, db: LandscapeDB) -> None:
        with db.engine.connect() as conn, ThreadPoolExecutor(max_workers=1) as worker:
            with conn.begin():
                _refused(db.engine)
            worker.submit(conn.begin).result()
            worker.submit(_refused, db.engine).result()
            require_no_active_transaction(db.engine)
            worker.submit(conn.rollback).result()
            with conn.begin():
                _refused(db.engine)
                worker.submit(require_no_active_transaction, db.engine).result()

    def test_same_engine_different_factories_and_multiple_connections(self, db: LandscapeDB) -> None:
        first, second = RecorderFactory(db), RecorderFactory(db)
        with first._db.engine.connect() as outer, second._db.engine.connect() as inner:
            require_no_active_transaction(db.engine)
            outer.begin()
            _refused(second._db.engine)
            inner.begin()
            outer.rollback()
            _refused(first._db.engine)
            inner.commit()
            require_no_active_transaction(db.engine)
            outer.exec_driver_sql("SELECT 1")
            _refused(db.engine)
            outer.commit()
            require_no_active_transaction(db.engine)

    def test_savepoints_and_completion_hooks_keep_outer_owner(self, db: LandscapeDB) -> None:
        observed: list[str] = []
        with db.engine.connect() as conn:

            @event.listens_for(conn, "commit")
            def check_commit(connection: Connection) -> None:
                _refused(connection.engine)
                observed.append("commit")

            @event.listens_for(conn, "rollback")
            def check_rollback(connection: Connection) -> None:
                _refused(connection.engine)
                observed.append("rollback")

            with conn.begin():
                conn.exec_driver_sql("SELECT 1")
                with conn.begin_nested():
                    _refused(db.engine)
                _refused(db.engine)
                savepoint = conn.begin_nested()
                savepoint.rollback()
                _refused(db.engine)
            require_no_active_transaction(db.engine)
            conn.begin()
            conn.rollback()
            require_no_active_transaction(db.engine)
        assert observed == ["commit", "rollback"]

    def test_rollback_close_and_reuse(self, db: LandscapeDB) -> None:
        with pytest.raises(LookupError, match="body failure"), db.write_connection():
            _refused(db.engine)
            raise LookupError("body failure")
        require_no_active_transaction(db.engine)
        with db.engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
            _refused(db.engine)
            conn.close()
            require_no_active_transaction(db.engine)
        with db.read_only_connection():
            _refused(db.engine)
        require_no_active_transaction(db.engine)

    def test_invalidation_does_not_trigger_an_implicit_reconnect(self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        with db.engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
            _refused(db.engine)
            conn.invalidate()
            assert conn.invalidated
            with monkeypatch.context() as patch:
                patch.setattr(db.engine.pool, "connect", lambda: pytest.fail("ownership check attempted a reconnect"))
                require_no_active_transaction(db.engine)
            conn.rollback()
            conn.exec_driver_sql("SELECT 1")
            _refused(db.engine)
        require_no_active_transaction(db.engine)

    @pytest.mark.parametrize("completion", ["commit", "rollback"])
    def test_failed_completion_does_not_hide_physical_transaction(self, db: LandscapeDB, completion: str) -> None:
        class Refused(Exception):
            pass

        with db.engine.connect() as conn:

            @event.listens_for(conn, completion)
            def refuse(connection: Connection) -> None:
                _refused(connection.engine)
                raise Refused

            tx = conn.begin()
            conn.exec_driver_sql("SELECT 1")
            with pytest.raises(Refused):
                if completion == "commit":
                    tx.commit()
                else:
                    tx.rollback()
            assert not conn.in_transaction()
            _refused(db.engine)
            conn.connection.rollback()
            require_no_active_transaction(db.engine)
            conn.rollback()


class TestSQLiteTransactionOwnership(TransactionOwnershipCases):
    @pytest.fixture
    def db(self, tmp_path: Path) -> Iterator[LandscapeDB]:
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'owned.db'}") as db:
            yield db


def test_same_url_and_copied_context_do_not_claim_another_worker() -> None:
    with LandscapeDB.in_memory() as db, LandscapeDB.in_memory() as other, ThreadPoolExecutor(max_workers=1) as pool:
        assert db.engine.url == other.engine.url and db.engine is not other.engine
        assert isinstance(db.engine.pool, StaticPool)
        with db.write_connection():
            _refused(db.engine)
            require_no_active_transaction(other.engine)
            context = copy_context()
            pool.submit(context.run, require_no_active_transaction, db.engine).result()
            with other.write_connection():
                _refused(other.engine)
                _refused(db.engine)
            require_no_active_transaction(other.engine)
            _refused(db.engine)
        context.run(require_no_active_transaction, db.engine)


def test_no_nested_checkout_for_saturated_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with LandscapeDB(f"sqlite:///{tmp_path / 'one.db'}", pool_size=1, max_overflow=0, pool_timeout=0.01) as db:
        with db.write_connection():
            with monkeypatch.context() as patch:
                patch.setattr(db.engine.pool, "connect", lambda: pytest.fail("ownership check attempted a second checkout"))
                _refused(db.engine)
            with pytest.raises(TimeoutError):
                db.engine.connect()
            _refused(db.engine)
        require_no_active_transaction(db.engine)


def test_sqlite_begin_callbacks_see_physical_transaction_before_sqlalchemy_root() -> None:
    with LandscapeDB.in_memory() as db:
        observed: list[str] = []

        @event.listens_for(db.engine, "after_cursor_execute")
        def reenter(connection: Connection, cursor: object, statement: str, parameters: object, context: object, executemany: bool) -> None:
            if statement in {"BEGIN", "BEGIN IMMEDIATE"}:
                assert not connection.in_transaction()
                _refused(db.engine)
                observed.append(statement)

        with db.engine.begin():
            _refused(db.engine)
        with db.write_connection():
            _refused(db.engine)
        assert observed == ["BEGIN", "BEGIN IMMEDIATE"]
        require_no_active_transaction(db.engine)


def test_failed_second_begin_on_static_pool_cannot_erase_original_owner() -> None:
    class Refused(Exception):
        pass

    with LandscapeDB.in_memory() as db, db.engine.connect() as sibling, ThreadPoolExecutor(max_workers=1) as worker:

        @event.listens_for(sibling, "before_cursor_execute")
        def refuse(connection: Connection, cursor: object, statement: str, parameters: object, context: object, executemany: bool) -> None:
            assert statement == "BEGIN"
            raise Refused

        with db.engine.begin() as first:
            assert first.connection.driver_connection is sibling.connection.driver_connection
            _refused(db.engine)
            with pytest.raises(Refused):
                worker.submit(sibling.begin).result()
            _refused(db.engine)
            worker.submit(require_no_active_transaction, db.engine).result()
        require_no_active_transaction(db.engine)


def test_failed_journal_precommit_releases_owner_after_physical_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'journal.db'}", dump_to_jsonl=True) as db, db.engine.connect() as conn:
        attempts: list[str] = []

        def serialize(record: JournalRecord) -> str:
            attempts.append(record["statement"])
            require_no_active_transaction(db.engine)
            pytest.fail("journal precommit admitted a nested acquisition")

        monkeypatch.setattr(LandscapeJournal, "_serialize_record", staticmethod(serialize))
        tx = conn.begin()
        conn.execute(update(calls_table).where(calls_table.c.call_id == "absent").values(request_ref="f" * 64))
        with pytest.raises(NestedAcquisitionError):
            tx.commit()
        assert len(attempts) == 1 and attempts[0].startswith("UPDATE calls")
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection) and not driver.in_transaction
        require_no_active_transaction(db.engine)


def test_sqlcipher_reports_idle_after_commit(tmp_path: Path) -> None:
    pytest.importorskip("sqlcipher3")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'cipher.db'}", passphrase="synthetic test phrase") as db, db.engine.connect() as conn:
        with conn.begin():
            _refused(db.engine)
        require_no_active_transaction(db.engine)


def test_refused_sqlite_begin_does_not_poison_connection() -> None:
    def deny_begin(action: int, operation: str | None, arg: str | None, database: str | None, trigger: str | None) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and operation == "BEGIN":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with LandscapeDB.in_memory() as db, db.engine.connect() as conn:
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection)
        driver.set_authorizer(deny_begin)
        with pytest.raises(DatabaseError):
            conn.begin()
        driver.set_authorizer(None)
        assert not driver.in_transaction
        require_no_active_transaction(db.engine)
        with conn.begin():
            _refused(db.engine)
        require_no_active_transaction(db.engine)


def test_sqlite_failed_commit_remains_held_until_driver_rollback(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'failed.db'}") as db, db.engine.connect() as conn:
        conn.exec_driver_sql("CREATE TEMP TABLE parent (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TEMP TABLE child (id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
        conn.commit()
        tx = conn.begin()
        conn.exec_driver_sql("INSERT INTO child VALUES (1)")
        with pytest.raises(IntegrityError):
            tx.commit()
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection) and driver.in_transaction and not conn.in_transaction()
        _refused(db.engine)
        conn.connection.rollback()
        assert not driver.in_transaction
        require_no_active_transaction(db.engine)
        conn.rollback()
