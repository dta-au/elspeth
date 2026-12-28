"""SQLite physical storage and epoch checks complement the shared schema cases."""

from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, payload_refusals_table, schema_identity_table
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.landscape.payload_ledger_cases import _NAMESPACE, _STORE, PayloadLedgerSchemaCases, _assert_refused, _reject


class TestSQLitePayloadLedger(PayloadLedgerSchemaCases):
    def test_retained_keys_on_replace(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            conn.execute(_STORE)
        _reject(ledger_db, _STORE.prefix_with("OR REPLACE").values(store_id="other"), "payload_store_identity already registered")
        with ledger_db.write_connection() as conn:
            conn.execute(_NAMESPACE)
        for statement in (_NAMESPACE.values(namespace="other"), _NAMESPACE.values(root_id="other")):
            _reject(ledger_db, statement.prefix_with("OR REPLACE"), "payload_namespaces already registered")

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

    @pytest.mark.parametrize("field", ["namespace", "run_id", "row_id", "worker_id", "evidence_json", "digest", "decision_key"])
    def test_sqlite_text_storage(self, ledger_db: LandscapeDB, tmp_path: Path, field: str) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "owner")
        statement = payload_refusals_table.insert().values(
            namespace=store.binding.namespace,
            run_id=store.run_id,
            row_id="row",
            worker_id=store.authority.worker_id,
            evidence_json="{}",
            digest="a" * 64,
            decision_key="b" * 64,
        )
        for value in (b"a" * 64, "a" * 64 + "\x00"):
            _reject(ledger_db, statement.values({field: value}), f"ck_payload_{field}_storage")
        with ledger_db.write_connection() as conn:
            conn.execute(statement)

    def test_binding_storage(self, ledger_db: LandscapeDB) -> None:
        for statement, fields in ((_STORE, ("store_id",)), (_NAMESPACE, ("namespace", "root_id", "store_id"))):
            for field in fields:
                for value in (b"text", "text\x00suffix"):
                    _reject(ledger_db, statement.values({field: value}), f"ck_payload_{field}_storage")
            with ledger_db.write_connection() as conn:
                conn.execute(statement)
