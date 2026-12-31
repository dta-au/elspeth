"""What the SQLite driver raises for a session store, made by the driver or with its own result code."""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError


def sqlite_engine() -> Engine:
    """An engine that only names the driver whose errors are judged."""
    return create_engine("sqlite://")


def refused(code: int, message: str) -> OperationalError:
    """A statement that the driver refused with ``code``."""
    error = sqlite3.OperationalError(message)
    error.sqlite_errorcode = code
    return OperationalError("SELECT 1", {}, error)


def busy_store() -> OperationalError:
    return refused(sqlite3.SQLITE_BUSY, "database is locked")


def undecodable_text() -> OperationalError:
    """A stored text that is not UTF-8: the same class as for a busy store, and no result code."""
    with sqlite_engine().connect() as conn, pytest.raises(OperationalError) as caught:
        conn.execute(text("SELECT CAST(x'ff' AS TEXT)")).all()
    return caught.value
