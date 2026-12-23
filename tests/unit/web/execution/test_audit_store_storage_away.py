"""An audit store whose storage is away gave no answer; one that is damaged gave an answer.

Every error here is raised by SQLite itself.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DatabaseError, OperationalError

from elspeth.core.landscape.database import sqlite_result_code
from elspeth.web.landscape_access import audit_store_did_not_answer


@pytest.mark.parametrize(
    ("path", "code"),
    [
        pytest.param("{tmp}/no such folder/landscape.db", sqlite3.SQLITE_CANTOPEN, id="cannot be opened"),
        # A process's own memory opens as a file and refuses a read of its first page.
        pytest.param("/proc/self/mem", sqlite3.SQLITE_IOERR, id="cannot be read"),
    ],
)
def test_a_store_that_cannot_be_opened_or_read_did_not_answer(tmp_path: Path, path: str, code: int) -> None:
    engine = create_engine(f"sqlite:///{path.format(tmp=tmp_path)}")
    with pytest.raises(OperationalError) as failure, engine.connect() as connection:
        connection.exec_driver_sql("SELECT name FROM sqlite_master").all()
    assert isinstance(failure.value.orig, sqlite3.Error)
    assert sqlite_result_code(failure.value.orig) & 0xFF == code
    assert audit_store_did_not_answer(failure.value, engine) is True


def test_a_damaged_store_answered(tmp_path: Path) -> None:
    damaged = tmp_path / "landscape.db"
    damaged.write_bytes(b"not a database" * 512)
    engine = create_engine(f"sqlite:///{damaged}")
    with pytest.raises(DatabaseError) as failure, engine.connect() as connection:
        connection.exec_driver_sql("SELECT name FROM sqlite_master").all()
    assert audit_store_did_not_answer(failure.value, engine) is False
