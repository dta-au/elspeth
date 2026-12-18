"""Resource cleanup during local authentication database opening."""

import os
import sqlite3
from contextlib import ExitStack
from pathlib import Path

import pytest

from elspeth.web.auth import local


def test_descriptor_close_failure_closes_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failure = OSError("descriptor close failed")
    descriptor: int | None = None
    connections: list[sqlite3.Connection] = []
    open_descriptor = local._open_owner_only_database
    real_close = os.close
    real_connect = sqlite3.connect

    def track_descriptor(path: Path, *, read_only: bool = False) -> int:
        nonlocal descriptor
        descriptor = open_descriptor(path, read_only=read_only)
        return descriptor

    def close_and_raise_once(fd: int) -> None:
        nonlocal descriptor
        real_close(fd)
        if fd == descriptor:
            descriptor = None
            raise failure

    with ExitStack() as cleanup:

        def track_connection(database: str) -> sqlite3.Connection:
            connection = real_connect(database)
            cleanup.callback(connection.close)
            connections.append(connection)
            return connection

        with monkeypatch.context() as patch:
            patch.setattr(local, "_open_owner_only_database", track_descriptor)
            patch.setattr("elspeth.web.auth.local.os.close", close_and_raise_once)
            patch.setattr("elspeth.web.auth.local.sqlite3.connect", track_connection)
            with pytest.raises(OSError) as excinfo:
                local._connect_owner_only_database(tmp_path / "auth.db")

        assert excinfo.value is failure
        (connection,) = connections
        with pytest.raises(sqlite3.ProgrammingError, match="Cannot operate on a closed database"):
            connection.execute("SELECT 1")
