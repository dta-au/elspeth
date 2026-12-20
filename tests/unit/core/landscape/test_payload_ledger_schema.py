"""SQLite payload ledger schema and admission."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, schema_identity_table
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


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


class TestSQLitePayloadLedger(PayloadLedgerSchemaCases):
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
