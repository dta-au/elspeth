"""Concurrent child headers serialize retries and preserve writer progress."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from threading import Event
from typing import Any

import psycopg.errors
import pytest
from sqlalchemy import Connection, event, select
from sqlalchemy.engine import ExceptionContext
from tests.fixtures import payload_postgres
from tests.fixtures.run_payload_admission import completed_source, promoted, staged
from tests.helpers.payload_clock import _wait_until_blocked
from tests.helpers.payload_writes import _another_process, owner_uses

from elspeth.contracts.enums import RunMode
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table, runs_table

pytestmark = pytest.mark.testcontainer
postgres_url = payload_postgres.postgres_url
ledger_db = payload_postgres.ledger_db


@contextmanager
def _no_deadlock(db: LandscapeDB) -> Iterator[None]:
    """The ledger repeats a step that PostgreSQL ended for a deadlock, so only the driver error shows it."""
    found: list[BaseException] = []

    def failed(context: ExceptionContext) -> None:
        if isinstance(context.original_exception, psycopg.errors.DeadlockDetected):
            found.append(context.original_exception)

    event.listen(db.engine, "handle_error", failed)
    try:
        yield
    finally:
        event.remove(db.engine, "handle_error", failed)
    assert not found


@pytest.mark.parametrize("other", ["same-start", "second-child", "standalone"])
def test_concurrent_header_after_content_insert(ledger_db: LandscapeDB, tmp_path: Path, other: str) -> None:
    completed_source(ledger_db, tmp_path, payloads=8)
    target = staged(ledger_db, tmp_path, run_id="target", source_run_id="origin")
    fingerprint = target.admission.fingerprint()
    stored, release = Event(), Event()
    inserts = []

    def pause(conn: Connection, stmt: object, *args: Any) -> None:
        from sqlalchemy import Insert

        if isinstance(stmt, Insert) and stmt.table is payload_uses_table:
            inserts.append(stmt)
            if not stored.is_set():
                stored.set()
                assert release.wait(60)

    keys = {sha256(f"source payload {i}".encode()).hexdigest() for i in range(8)}

    def expected(name: str) -> set[tuple[str, str, str, str, str, str]]:
        return {(target.store.binding.namespace, "RUN", name, "CONTENT", "", key) for key in keys}

    with _another_process(ledger_db) as separate, _no_deadlock(ledger_db), _no_deadlock(separate), ThreadPoolExecutor(2) as pool:
        beside = staged(separate, tmp_path, run_id="beside", source_run_id="origin" if other == "second-child" else None)
        if other == "standalone":
            writer = beside.activate(token=promoted(beside))
        event.listen(ledger_db.engine, "after_execute", pause)
        try:
            first = pool.submit(promoted, target, mode=RunMode.REPLAY)
            assert stored.wait(60)
            assert not owner_uses(separate, "RUN", "target")
            with separate.read_only_connection() as conn:
                assert conn.scalar(select(runs_table.c.run_id).where(runs_table.c.run_id == "target")) is None
            if other == "standalone":

                def write_after_copy() -> str:
                    digest = writer.store(b"source payload 3")
                    assert owner_uses(separate, "RUN", "target") == expected("target")
                    return digest

                writing = pool.submit(write_after_copy)
                _wait_until_blocked(ledger_db)
                assert not writing.done()
                assert not first.done()
            else:
                competing = pool.submit(promoted, target if other == "same-start" else beside, mode=RunMode.REPLAY)
                if other == "same-start":
                    _wait_until_blocked(ledger_db)
                    assert not competing.done()
            release.set()
            token = first.result(120)
            if other == "standalone":
                digest = sha256(b"source payload 3").hexdigest()
                assert writing.result(10) == digest
                assert owner_uses(separate, "RUN", "beside") == {(writer.binding.namespace, "RUN", "beside", "CONTENT", "", digest)}
            elif other == "same-start":
                assert competing.result(120) == token
            elif other == "second-child":
                competing.result(120)
                assert owner_uses(separate, "RUN", "beside") == expected("beside")
        finally:
            release.set()
            event.remove(ledger_db.engine, "after_execute", pause)
    assert len(inserts) == 1
    assert owner_uses(ledger_db, "RUN", "target") == expected("target")
    assert owner_uses(ledger_db, "RUN", "origin") == expected("origin")
    with ledger_db.read_only_connection() as conn:
        r = runs_table.c
        assert conn.execute(select(r.run_mode, r.replay_from_run_id, r.payload_admission_hash).where(r.run_id == "target")).one() == (
            "replay",
            "origin",
            fingerprint,
        )
    assert target.activate(token=token).retrieve(sha256(b"source payload 3").hexdigest()) == b"source payload 3"
