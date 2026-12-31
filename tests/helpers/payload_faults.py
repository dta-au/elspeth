"""Interruption points for real payload installations and owner transactions."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sqlalchemy import Connection, Insert, event

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.orchestrator import prepare_for_run
from tests.fixtures.run_payload_admission import promoted, staged


@contextmanager
def at_owner_commit(db: LandscapeDB, action: Callable[[], None], *, after: bool = False) -> Iterator[None]:
    """Interrupt only a transaction inserting uses. The after case loses the reply to a real commit."""
    target = None
    fired = False
    commit = db.engine.dialect.do_commit

    def writing(conn: Connection, statement: object, *args: Any) -> None:
        nonlocal target
        if isinstance(statement, Insert) and statement.table is payload_uses_table:
            target = conn.connection

    def rolled_back(conn: Connection) -> None:
        nonlocal target
        if target is conn.connection:
            target = None

    def committing(raw: Any) -> None:
        nonlocal target, fired
        hit = not fired and target is not None and raw is target
        if hit:
            fired = True
            target = None
            if not after:
                action()
        commit(raw)
        if hit and after:
            action()

    event.listen(db.engine, "after_execute", writing)
    event.listen(db.engine, "rollback", rolled_back)
    try:
        with patch.object(db.engine.dialect, "do_commit", committing):
            yield
    finally:
        event.remove(db.engine, "after_execute", writing)
        event.remove(db.engine, "rollback", rolled_back)


def _stage_and_publish(url: str, parent: Path, run_id: str, data: bytes, gate: Any) -> None:
    prepare_for_run()
    with LandscapeDB.from_url(url, create_tables=False) as db:
        context = staged(db, parent, run_id=run_id)
        store = context.activate(token=promoted(context))
        gate.wait(120)
        ref = store.store(data)
        assert store.retrieve(ref) == data


_FLIGHT = b"in flight when the process died"


def _die_at(url: str, binding: PayloadBinding, token: CoordinationToken, point: str) -> None:
    with LandscapeDB.from_url(url, create_tables=False) as db:
        store = RunPayloadStore.resume(db, binding=binding, token=token)
        rename = os.replace

        def replace(*args: Any, **kwargs: Any) -> None:
            if point == "temp_written":
                os._exit(73)
            rename(*args, **kwargs)
            if point == "renamed":
                os._exit(73)

        def registered(conn: Connection, statement: object, *args: Any) -> None:
            if isinstance(statement, Insert) and statement.table is payload_uses_table:
                os._exit(73)

        ref = sha256(_FLIGHT).hexdigest()
        with patch.object(os, "replace", replace):
            store.verify((ref,), content={ref: _FLIGHT})
        if point == "staged":
            os._exit(73)
        if point == "registered":
            event.listen(db.engine, "after_execute", registered)
        with at_owner_commit(db, lambda: os._exit(73) if point == "commit" else None):
            assert store.settle_staged() == (1, 0)
        os._exit(73 if point == "committed" else 1)


_WRITE = tuple(f"row {index} of the write".encode() for index in range(6))


def _die_in_a_write(url: str, binding: PayloadBinding, token: CoordinationToken, point: str) -> None:
    """Acquire the payloads of one output write in this process, and die at the named boundary."""
    with LandscapeDB.from_url(url, create_tables=False) as db:
        store = RunPayloadStore.resume(db, binding=binding, token=token)
        contents = {sha256(data).hexdigest(): data for data in _WRITE}
        sync, rename = os.fsync, os.replace
        renames, directories = 0, 0

        def synced(fd: int) -> None:
            nonlocal directories
            directory = stat.S_ISDIR(os.fstat(fd).st_mode)
            if directory and point == "all_renamed" and renames == len(contents):
                os._exit(73)
            sync(fd)
            directories += directory
            if (point == "first_file_synced" and not directory) or (point == "first_directory_synced" and directories == 1):
                os._exit(73)

        def renamed(*args: Any, **kwargs: Any) -> None:
            nonlocal renames
            rename(*args, **kwargs)
            renames += 1
            if point == "first_renamed":
                os._exit(73)

        install = files.install

        def installed(*args: Any, **kwargs: Any) -> None:
            install(*args, **kwargs)
            if point == "directories_synced" and renames == len(contents):
                os._exit(73)

        with patch.object(os, "fsync", synced), patch.object(os, "replace", renamed), patch.object(files, "install", installed):
            store.verify(tuple(contents), content=contents)
        os._exit(73 if point == "staged" else 1)
