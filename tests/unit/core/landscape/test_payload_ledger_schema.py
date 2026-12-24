"""SQLite payload ledger schema and admission."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_identity import PayloadAssociation
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, schema_identity_table
from elspeth.core.payload_ledger.retirement import _projection, retirement_page_on
from tests.unit.core.landscape.payload_ledger_cases import (
    _DIGEST,
    _EVENT,
    _INTENT,
    _NAMESPACE,
    _ORIGINAL,
    _STORE,
    PayloadLedgerSchemaCases,
    _assert_refused,
    _register,
    _reject,
)
from tests.unit.core.payload_ledger.test_retirement import _finish, _retire, _writer


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


class TestSQLitePayloadLedger(PayloadLedgerSchemaCases):
    def test_live_only_obligation_owner_index_is_refused(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql("DROP INDEX ix_payload_obligation_owner")
            conn.exec_driver_sql(
                "CREATE INDEX ix_payload_obligation_owner ON payload_obligations "
                "(kind, holder_id, generation, sha256, incarnation) WHERE retirement_id IS NULL"
            )
        _assert_refused(ledger_db)

    def test_retirement_seeks_exact_obligation_history(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        writer = _writer(ledger_db, tmp_path)
        keys = tuple(f"{i:064x}" for i in range(1, 65))
        seal = writer.seal(*keys)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), tuple(PayloadAssociation(f"field-{i}", key, False) for i, key in enumerate(keys)))
        cutoff = _finish(writer)
        with ledger_db.write_connection() as conn:
            (member,) = retirement_page_on(conn, writer.binding, cutoff=cutoff, limit=1)
            before = _projection(conn, member, None)
        _retire(writer, member)
        with ledger_db.connection() as conn:
            # Explain the actual field and edge reads, including the nested publication lookup.
            statements: list[str] = []
            driver = conn.connection.driver_connection
            assert isinstance(driver, sqlite3.Connection)
            driver.set_trace_callback(statements.append)
            try:
                assert _projection(conn, member, "decision") == before
            finally:
                driver.set_trace_callback(None)
            reads = [sql for sql in statements if "FROM payload_obligations" in sql]
            assert len(reads) == 2, statements
            seek = "ix_payload_obligation_owner (kind=? AND holder_id=? AND generation=? AND sha256=? AND incarnation=? AND namespace=?)"
            for sql in reads:
                steps = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql).all()
                assert any("SEARCH payload_obligations" in step.detail and seek in step.detail for step in steps), steps

    def test_invalidated_page_does_not_walk_unrelated_attempts(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.connection() as conn:
            steps = conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT * FROM payload_attempts WHERE namespace = ? AND state = ? ORDER BY attempt_id LIMIT ?",
                ("ns", "INVALIDATED", 2),
            ).all()
        assert any("ix_payload_attempts_invalidated" in step.detail for step in steps), steps

    def test_retained_keys_on_replace(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            conn.execute(_STORE)
        _reject(ledger_db, _STORE.prefix_with("OR REPLACE").values(store_id="other"), "payload_store_identity already registered")
        with ledger_db.write_connection() as conn:
            conn.execute(_NAMESPACE)
        for statement in (_NAMESPACE.values(namespace="other"), _NAMESPACE.values(root_id="other")):
            _reject(ledger_db, statement.prefix_with("OR REPLACE"), "payload_namespaces already registered")
        event = _EVENT.values(event_id="DISCREPANCY", event_kind="DISCREPANCY")
        for statement in (_DIGEST, _INTENT, event, _ORIGINAL):
            with ledger_db.write_connection() as conn:
                conn.execute(statement)
            _reject(ledger_db, statement.prefix_with("OR REPLACE"), f"{statement.table.name} already registered")

    @pytest.mark.parametrize("stamp", ["identity", "pragma", "unstamped"])
    def test_each_epoch_stamp_is_required(self, ledger_db: LandscapeDB, stamp: str) -> None:
        identity = SQLITE_SCHEMA_EPOCH - (stamp == "identity")
        pragma = 0 if stamp == "unstamped" else SQLITE_SCHEMA_EPOCH - (stamp == "pragma")
        with ledger_db.write_connection() as conn:
            conn.execute(schema_identity_table.update().values(schema_epoch=identity))
            conn.exec_driver_sql(f"PRAGMA user_version = {pragma}")
        _assert_refused(ledger_db)
        with ledger_db.connection() as conn:
            assert conn.execute(select(schema_identity_table.c.schema_epoch)).scalar_one() == identity
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == pragma

    def test_sqlite_counter_storage(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        for invalid in (1.5, "invalid", b"1"):
            _reject(ledger_db, _DIGEST.values(incarnation=invalid), "ck_payload_digest_counter_type")
            _reject(ledger_db, _INTENT.values(ticket=invalid), "ck_payload_intent_ticket_type")
        _reject(ledger_db, _DIGEST.values(protection_hint=0.5), "ck_payload_digest_hint")

    def test_sqlite_digest_storage(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        with ledger_db.write_connection() as conn:
            conn.execute(_EVENT.values(event_id="DISCREPANCY", event_kind="DISCREPANCY"))
        for statement in (_DIGEST, _EVENT, _ORIGINAL):
            for value in ("a" * 64 + "\x00", b"a" * 64):
                _reject(ledger_db, statement.values(sha256=value), "ck_payload_sha256_storage")

    def test_sqlite_text_storage(self, ledger_db: LandscapeDB) -> None:
        discrepancy = _EVENT.values(event_kind="DISCREPANCY", event_id="DISCREPANCY")
        for statement, fields in (
            (_STORE, ("store_id",)),
            (_NAMESPACE, ("namespace", "root_id", "store_id")),
            (_DIGEST, ("namespace", "byte_receipt")),
            (_INTENT, ("namespace", "owner_id")),
            (discrepancy, ("namespace", "event_id", "actor_id", "operation_id", "evidence_json")),
            (_ORIGINAL.values(repair_event_id="REPAIR"), ("namespace", "original_event_id", "repair_event_id", "clearance_event_id")),
        ):
            for field in fields:
                for value in (b"text", "text\x00suffix"):
                    _reject(ledger_db, statement.values({field: value}), f"ck_payload_{field}_storage")
            with ledger_db.write_connection() as conn:
                conn.execute(statement)
                if statement is discrepancy:
                    conn.execute(_EVENT.values(event_kind="REPAIR", event_id="REPAIR"))
