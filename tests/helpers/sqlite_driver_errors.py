"""Real errors of SQLite's driver, each with the driver's own result code, as SQLAlchemy hands them on."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Literal
from uuid import uuid4

from sqlalchemy.exc import OperationalError


def sqlite_driver_error(directory: Path, kind: Literal["busy", "missing table", "read-only"]) -> OperationalError:
    """Make SQLite raise the error of ``kind`` on a scratch file in ``directory`` and wrap it as SQLAlchemy does.

    ``busy``: another connection holds the write lock. ``missing table`` and
    ``read-only``: the store answered, and the answer is a fault that no wait
    mends.
    """
    path = directory / f"driver-error-{uuid4().hex}.db"
    holder = sqlite3.connect(path, isolation_level=None)
    asking: sqlite3.Connection | None = None
    try:
        holder.execute("CREATE TABLE kept (value)")
        try:
            if kind == "busy":
                holder.execute("BEGIN IMMEDIATE")
                asking = sqlite3.connect(path, timeout=0, isolation_level=None)
                asking.execute("BEGIN IMMEDIATE")
            elif kind == "missing table":
                holder.execute("SELECT value FROM absent")
            else:
                asking = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
                asking.execute("INSERT INTO kept VALUES (1)")
        except sqlite3.OperationalError as raised:
            return OperationalError("composer_operations", {}, raised)
    finally:
        if asking is not None:
            asking.close()
        holder.close()
    raise AssertionError(f"SQLite raised nothing for {kind!r}")
