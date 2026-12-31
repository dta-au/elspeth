"""Bounded write transactions and independently budgeted reads."""

from dataclasses import replace
from pathlib import Path
from time import monotonic

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError, PayloadContentionError, PayloadDeadlineError, _transaction
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.helpers.payload_arbitration import limits, writer
from tests.helpers.payload_arbitration import supplied_binding as supplied_binding


class ArbitrationCases:
    def test_nested_before_checkout(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        def unexpected(*args: object) -> None:
            pytest.fail("checked out a second connection")

        for context in (ledger_db.write_connection(), ledger_db.connection(), writer(ledger_db, binding)):
            with context as owner:
                owner.execute(select(1))
                event.listen(ledger_db.engine, "checkout", unexpected)
                try:
                    with pytest.raises(NestedAcquisitionError), writer(ledger_db, binding):
                        pytest.fail("nested arbitration")
                    assert owner.in_transaction()
                finally:
                    event.remove(ledger_db.engine, "checkout", unexpected)
            assert owner.closed

    @pytest.mark.parametrize("read_only", [True, False])
    def test_expired_before_checkout(self, ledger_db: LandscapeDB, read_only: bool) -> None:
        with pytest.raises(PayloadDeadlineError), _transaction(ledger_db, limits(), monotonic() - 1, read_only=read_only):
            pytest.fail("expired phase admitted")


class TestSQLiteArbitration(ArbitrationCases):
    def test_journal_follows_the_committed_registration(self, tmp_path: Path) -> None:
        from elspeth.core.landscape.schema import sidecar_journal_outbox_table as outbox
        from elspeth.core.landscape.schema import sidecar_journal_receipts_table as receipts
        from tests.fixtures.payload_files import _DATA, _KEY
        from tests.helpers.payload_faults import at_owner_commit
        from tests.helpers.payload_writes import _leader

        journal = tmp_path / "journal.jsonl"
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'journal.db'}", dump_to_jsonl=True, dump_to_jsonl_path=str(journal)) as db:
            store, _ = _leader(db, tmp_path)
            with db.read_only_connection() as conn:
                delivered = set(conn.scalars(select(receipts.c.batch_id)))
            baseline = journal.read_bytes()
            observed = []

            def before_commit() -> None:
                observed.append(journal.read_bytes())

            with at_owner_commit(db, before_commit):
                assert store.store(_DATA) == _KEY
            assert observed == [baseline]
            appended = journal.read_bytes()[len(baseline) :]
            assert b"payload_uses" in appended and _KEY.encode() in appended
            with db.read_only_connection() as conn:
                assert conn.scalar(select(outbox.c.batch_id)) is None
                assert len(set(conn.scalars(select(receipts.c.batch_id))) - delivered) == 1

    def test_cipher_busy_begin_is_a_deferral(self, tmp_path: Path) -> None:
        url = f"sqlite:///{tmp_path / 'cipher.db'}"
        with LandscapeDB.from_url(url, passphrase="fixture") as db, LandscapeDB.from_url(url, passphrase="fixture") as rival:
            bound = provision_payload_root(db, tmp_path / "cipher-payload")
            with rival.write_connection(), pytest.raises(PayloadContentionError), writer(db, bound):
                pytest.fail("contended SQLCipher transaction admitted")
            with writer(db, bound) as conn:
                assert conn.in_transaction()

    @pytest.mark.parametrize(
        ("name", "value"),
        [("idle_timeout_ms", True), ("statement_timeout_ms", 80), ("lock_timeout_ms", 0), ("confirmation_timeout_ms", 2**31)],
    )
    def test_invalid_budgets_are_refused(self, name: str, value: int) -> None:
        with pytest.raises(PayloadLedgerError):
            replace(limits(), **{name: value})

    def test_static_pool_detects_nesting(self, tmp_path: Path) -> None:
        with LandscapeDB.in_memory() as db:
            bound = provision_payload_root(db, tmp_path / "static-payload")
            with writer(db, bound), pytest.raises(NestedAcquisitionError), writer(db, bound):
                pytest.fail("nested writer")

    def test_busy_begin_restores_timeout_on_same_driver(self, ledger_db: LandscapeDB, binding: PayloadBinding, tmp_path: Path) -> None:
        engine = ledger_db.engine
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as rival:
            with engine.connect() as idle:
                raw = idle.connection.driver_connection
                assert raw.execute("PRAGMA busy_timeout").fetchone() == (5000,)
            with rival.write_connection():
                with pytest.raises(PayloadContentionError), writer(ledger_db, binding):
                    pytest.fail("contended transaction should not be admitted")
                with engine.connect() as after:
                    assert after.connection.driver_connection is raw
                    assert raw.execute("PRAGMA busy_timeout").fetchone() == (5000,)
            with writer(ledger_db, binding) as conn:
                assert conn.connection.driver_connection is raw
                assert raw.execute("PRAGMA busy_timeout").fetchone() == (limits().lock_timeout_ms,)
            assert raw.execute("PRAGMA busy_timeout").fetchone() == (5000,)

    def test_sql_errors_are_not_all_contention(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        with pytest.raises(OperationalError), writer(ledger_db, binding) as conn:
            conn.exec_driver_sql("SELECT * FROM missing_table")
        with writer(ledger_db, binding) as conn:
            assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
