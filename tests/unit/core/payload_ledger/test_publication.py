"""Exact field occurrences and rollback at the real owner transaction."""

from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.contracts.scheduler import SourceIngestSpec
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import operations_table, rows_table, tokens_table
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.payload_ledger.row_references import settle_on
from elspeth.core.payload_ledger.uses import PayloadUse, write_uses_on
from tests.fixtures.landscape import make_factory, recorded_read_ordinal
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.helpers.payload_faults import at_owner_commit
from tests.helpers.payload_writes import _another_process, _leader, _leading, _row, _source, expected_sites, owner_uses, source_snapshot


class PublicationCases:
    def test_source_and_repeated_snapshot_preserve_the_exact_union(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        _source(store)
        content = b"same child"
        digest = sha256(content).hexdigest()
        expected = {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", digest)}
        for i in range(2):
            op, fields = source_snapshot(store, content)
            expected.update(expected_sites(store, "operations", op, fields))
            key = f"row-{i}"
            ref = _row(store, key, {"value": 1}, index=i)
            site = stable_hash((store.run_id, "rows", key)) + stable_hash("source_data_ref")
            expected.add((store.binding.namespace, "RUN", store.run_id, "CONTENT", site, ref))
        with _another_process(ledger_db) as other:
            assert owner_uses(other, "RUN", store.run_id) == expected
            with other.read_only_connection() as conn:
                assert set(conn.scalars(select(operations_table.c.status))) == {"completed"}
                assert set(conn.scalars(select(rows_table.c.row_id))) == {"row-0", "row-1"}

    def test_identical_retry_preserves_one_site_and_refuses_a_second_digest(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, leader = _leader(ledger_db, tmp_path)
        _source(store)
        ref = _row(store, "row", {"id": 1})
        prefix = stable_hash((store.run_id, "rows", "row"))
        use = PayloadUse(store.binding.namespace, "RUN", store.run_id, "CONTENT", prefix + stable_hash("source_data_ref"), ref)
        with _leading(store, leader) as conn:
            write_uses_on(conn, [use, use])
            settle_on(conn, store, {prefix: (use,)}, prior=True)
        with pytest.raises(IntegrityError), _leading(store, leader) as conn:
            write_uses_on(conn, [use._replace(digest=stable_hash({"id": 2}))])
        assert owner_uses(ledger_db, "RUN", store.run_id) == {use}

    @pytest.mark.parametrize("fault", ["absent", "added", "changed", "foreign"])
    def test_no_second_owner_can_mask_a_changed_site(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        store, leader = _leader(ledger_db, tmp_path)
        _source(store)
        ref = _row(store, "one", {"id": 1})
        _row(store, "two", {"id": 1}, index=1)
        prefix = stable_hash((store.run_id, "rows", "one"))
        use = PayloadUse(store.binding.namespace, "RUN", store.run_id, "CONTENT", prefix + stable_hash("source_data_ref"), ref)
        with ledger_db.write_connection() as conn:
            if fault in ("absent", "changed"):
                conn.exec_driver_sql(
                    "DROP TRIGGER trg_payload_uses_delete" + (" ON payload_uses" if conn.dialect.name == "postgresql" else "")
                )
                assert conn.execute(uses.delete().where(uses.c.site == use.site)).rowcount == 1
            if fault == "changed":
                write_uses_on(conn, [use._replace(digest=stable_hash({"id": 2}))])
            elif fault == "added":
                write_uses_on(conn, [use._replace(site=prefix + stable_hash("unexpected"))])
        before = owner_uses(ledger_db, "RUN", store.run_id)
        with pytest.raises(AuditIntegrityError, match=r"sites|owner"), _leading(store, leader) as conn:
            settle_on(conn, store, {prefix: (use._replace(owner_id="wrong") if fault == "foreign" else use,)}, prior=True)
        assert owner_uses(ledger_db, "RUN", store.run_id) == before

    def test_write_requires_the_owner_connection(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        with ledger_db.read_only_connection() as conn, pytest.raises(AuditIntegrityError, match="write transaction"):
            write_uses_on(conn, ())
        with _another_process(ledger_db) as other, other.write_connection() as conn, pytest.raises(AuditIntegrityError, match="owner"):
            settle_on(conn, store, {}, prior=False)
        assert not owner_uses(ledger_db, "RUN", store.run_id)

    def test_rollback_with_installed_bytes_confers_no_read_access(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, leader = _leader(ledger_db, tmp_path)
        _source(store)
        repo = make_factory(ledger_db, payload_store=store).data_flow
        data: dict[str, object] = {"id": 1}
        source = SourceIngestSpec("source", recorded_read_ordinal(), 0, 0, 0, "row", "child", data)
        prepared = repo.prepare_source_row(coordination_token=leader, source=source)
        with pytest.raises(RuntimeError, match="stop after owner"), _leading(store, leader) as conn:
            repo.insert_row_with_token_on(conn, coordination_token=leader, prepared=prepared)
            assert conn.scalar(select(uses.c.digest)) == stable_hash(data)
            raise RuntimeError("stop after owner")
        with ledger_db.read_only_connection() as conn:
            for table in (rows_table, tokens_table, uses):
                assert conn.execute(select(table)).all() == []
        ref = stable_hash(data)
        assert (store.binding.root / ref[:2] / ref).read_bytes() == b'{"id":1}'
        with pytest.raises(PayloadNotFoundError):
            store.read_registered(ref, declared=False)
        assert not owner_uses(ledger_db, "RUN", store.run_id)
        assert _row(store, "row", data) == ref

    def test_lost_reply_confirms_committed_operation_and_exact_sites(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, leader = _leader(ledger_db, tmp_path)
        _source(store)
        repo = make_factory(ledger_db, payload_store=store).execution
        data = {"source_plugin": "csv"}
        lost = []

        def disconnect() -> None:
            lost.append(True)
            raise DBAPIError(None, None, ConnectionError("lost commit reply"), connection_invalidated=True)

        with at_owner_commit(ledger_db, disconnect, after=True):
            op = repo.begin_operation("source", "source_load", coordination_token=leader, input_data=data)
        assert lost == [True]
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(operations_table.c.operation_id, operations_table.c.status)).one() == (op.operation_id, "open")
        site = stable_hash((store.run_id, "operations", op.operation_id)) + stable_hash("input_data_ref")
        assert owner_uses(ledger_db, "RUN", store.run_id) == {
            (store.binding.namespace, "RUN", store.run_id, "CONTENT", site, stable_hash(data))
        }


class TestSQLitePublication(PublicationCases):
    """Disk-backed SQLite."""
