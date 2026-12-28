"""Real cursor fetches, bounded member writes and rollback at the last page."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, overload
from uuid import uuid4

import pytest
from sqlalchemy import Connection, event, select
from sqlalchemy.engine import ExecutionContext

from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_dependencies import DependencyKind, DependencyManifest, PayloadDependency
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table
from elspeth.core.payload_ledger.grants import _uses_on
from elspeth.core.payload_ledger.row_references import prepare_uses, settle_on
from elspeth.core.payload_ledger.uses import recorded_on, sites_on
from tests.fixtures.landscape import record_statement_binds
from tests.fixtures.payload_grants import _deadline, make_share
from tests.fixtures.run_payload_admission import finish_run, promoted, staged
from tests.helpers.payload_writes import _leader, _leading, owner_uses


@dataclass
class _Read:
    chunk: int | None
    requested: list[int] = field(default_factory=list)
    batches: list[int] = field(default_factory=list)
    buffered: list[int] = field(default_factory=list)


class RecordingCursor:
    """Only the SQLite driver cursor and actual named PostgreSQL cursor mix this in."""

    observed: _Read | None = None

    def fetched(self, size: int, count: int) -> None:
        if self.observed is not None:
            self.observed.requested.append(size)
            self.observed.batches.append(count)


class _SQLiteCursor(sqlite3.Cursor, RecordingCursor):
    def fetchmany(self, size: int | None = None) -> list[Any]:
        if size is None:
            size = self.arraysize
        rows = super().fetchmany(size)
        self.fetched(size, len(rows))
        return rows

    def fetchall(self) -> list[Any]:
        rows = super().fetchall()
        if self.observed is not None:
            self.observed.buffered.append(len(rows))
        return rows


class _SQLiteConnection(sqlite3.Connection):
    @overload
    def cursor(self, factory: None = None) -> sqlite3.Cursor: ...

    @overload
    def cursor[T: sqlite3.Cursor](self, factory: Callable[[sqlite3.Connection], T]) -> T: ...

    def cursor(self, factory: Callable[[sqlite3.Connection], sqlite3.Cursor] | None = None) -> sqlite3.Cursor:
        return super().cursor(_SQLiteCursor if factory is None else factory)


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}", connect_args={"factory": _SQLiteConnection}) as db:
        yield db


class PagingCases:
    @pytest.mark.parametrize("count", [0, 1, 2501])
    def test_long_manifest_keeps_every_occurrence(self, ledger_db: LandscapeDB, tmp_path: Path, count: int) -> None:
        store, leader = _leader(ledger_db, tmp_path)
        ref = store.store(b"same image")
        entries = tuple(PayloadDependency(ref, "reader", "images", DependencyKind.IMAGE, i) for i in range(count))
        prefix = stable_hash((store.run_id, "calls", "manifest"))
        expected = {
            (
                store.binding.namespace,
                "RUN",
                store.run_id,
                "CONTENT",
                prefix + stable_hash(canonical_json(["image", "reader", "images", i])),
                ref,
            )
            for i in range(count)
        }
        facts = prepare_uses(store, prefix, manifest=DependencyManifest(entries))
        with record_statement_binds() as binds, _leading(store, leader) as conn:
            settle_on(conn, store, {prefix: facts}, prior=False)
            settle_on(conn, store, {prefix: facts}, prior=True)
            assert recorded_on(conn, facts) == expected
            assert sites_on(conn, namespace=store.binding.namespace, run_id=store.run_id, prefixes=[prefix]) == expected
        assert binds.executions > 0 and binds.max_binds <= 999
        assert owner_uses(ledger_db, "RUN", store.run_id) == expected | {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", ref)}
        if count:
            with pytest.raises(AuditIntegrityError, match="site"), _leading(store, leader) as conn:
                settle_on(conn, store, {prefix: facts[:-1]}, prior=True)

    def test_inheritance_copies_distinct_content_and_no_reader_or_supply(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from tests.fixtures.run_payload_admission import WEB_POLICY

        parent = staged(ledger_db, tmp_path, run_id="origin", policy=WEB_POLICY)
        keys = set()
        for i in range(1001):
            data = f"input-{i}".encode()
            keys.add(sha256(data).hexdigest())
            parent.store.store_as(data, field_name=f"field-{i}", critical=True)
        parent.store.store_as(b"input-0", field_name="again", critical=False)
        with record_statement_binds() as binds:
            store = parent.activate(token=promoted(parent))
            finish_run(store)
            for source, target in (("origin", "replay"), ("replay", "again")):
                stage = staged(ledger_db, tmp_path, run_id=target, source_run_id=source, policy=WEB_POLICY)
                child = stage.activate(token=promoted(stage, mode=RunMode.REPLAY))
                assert owner_uses(ledger_db, "RUN", target) == {
                    (store.binding.namespace, "RUN", target, "CONTENT", "", ref) for ref in keys
                }
                finish_run(child)
        assert binds.executions > 0 and binds.max_binds <= 999

    def test_grant_readback_uses_bounded_driver_pages(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        service, _ = make_share(ledger_db, tmp_path)
        data = tuple(str(i).encode() for i in range(203))
        grant = service.create(grant_id=str(uuid4()), scope="import", expires_at=_deadline(ledger_db), snapshot=b"snapshot", files=data)
        observed: list[_Read] = []

        def record(conn: Connection, cursor: Any, sql: str, parameters: object, context: ExecutionContext, many: bool) -> None:
            if "FROM payload_uses" in sql:
                read = _Read(context.execution_options.get("yield_per"))
                observed.append(read)
                if isinstance(cursor, RecordingCursor):
                    cursor.observed = read
                else:
                    read.buffered.append(cursor.rowcount)

        with ledger_db.read_only_connection() as conn:
            event.listen(conn, "after_cursor_execute", record)
            assert len(conn.execute(select(payload_uses_table).where(payload_uses_table.c.owner_id == grant.grant_id)).all()) == 204
            assert observed.pop().buffered == [204]
            actual = _uses_on(conn, grant)
            assert {(r.purpose, r.digest) for r in actual} == {("CONTENT", sha256(d).hexdigest()) for d in data} | {
                ("SNAPSHOT", sha256(b"snapshot").hexdigest())
            }
            (streamed,) = observed
            assert streamed.chunk == 100 and not streamed.buffered
            assert sum(streamed.batches) == 204 and 0 < min(streamed.requested) <= max(streamed.requested) <= 100
            assert conn.execute(select(payload_uses_table.c.owner_id).limit(1)).first() is not None
            assert observed[-1].chunk is None


class TestSQLitePaging(PagingCases):
    """Observe the real SQLite cursor."""
