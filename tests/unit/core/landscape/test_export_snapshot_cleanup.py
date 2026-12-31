"""Export snapshots release the physical transaction even when COMMIT fails."""

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DatabaseError

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.export_read_model import open_export_read_transaction


def test_failed_export_commit_returns_no_live_snapshot_to_the_pool(tmp_path: Path) -> None:
    """An inactive SQLAlchemy transaction can still have an open SQLite snapshot."""
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'export.db'}", pool_size=1, max_overflow=0) as db:
        checkins: list[bool] = []
        refused: list[str] = []

        def deny_commit(action: int, operation: str | None, arg: str | None, database: str | None, trigger: str | None) -> int:
            if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                refused.append(operation)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        @event.listens_for(db.engine, "checkin")
        def observe_transaction(driver: sqlite3.Connection, record: object) -> None:
            checkins.append(driver.in_transaction)

        with pytest.raises(DatabaseError), open_export_read_transaction(db.engine) as snapshot:
            assert snapshot.get_run("absent") is None
            driver = snapshot.connection.connection.driver_connection
            assert isinstance(driver, sqlite3.Connection)
            assert driver.in_transaction
            driver.set_authorizer(deny_commit)

        assert refused == ["COMMIT"]
        assert checkins == [False]
        with db.engine.connect() as conn:
            assert conn.connection.driver_connection is driver
            driver.set_authorizer(None)
            with conn.begin():
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
