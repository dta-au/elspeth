"""File installation does not commit owner evidence."""

import multiprocessing
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadLedgerError
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import PayloadUse, sites_on, write_uses_on
from tests.fixtures.payload_files import X, _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.helpers.payload_faults import _FLIGHT, _die_at, at_owner_commit
from tests.helpers.payload_sqlite import _sqlite_work
from tests.helpers.payload_writes import _leader, _leading, owner_uses


def test_exact_role_scalars() -> None:
    for digest in ("A" * 64, "a" * 65, "", X + "\x00"):
        with pytest.raises(PayloadLedgerError):
            PayloadAssociation("field", digest, True)
    with pytest.raises(PayloadLedgerError):
        PayloadAssociation("field", X, cast(bool, 1))
    for name in ("", "a" * 513, "\x00", "\ud800"):
        with pytest.raises(PayloadLedgerError):
            PayloadAssociation(name, X, True)


class AttemptCases:
    @pytest.mark.parametrize("count", [2, 251])
    def test_multi_file_owner_is_atomic(self, ledger_db: LandscapeDB, tmp_path: Path, count: int) -> None:
        store, token = _leader(ledger_db, tmp_path)
        content = {sha256(data).hexdigest(): data for data in (str(i).encode() for i in range(count))}
        store.verify(tuple(content), content=content)
        facts = {PayloadUse(store.binding.namespace, "RUN", token.run_id, "CONTENT", "", key) for key in content}
        with ledger_db.read_only_connection() as conn, pytest.raises(AuditIntegrityError, match="transaction"):
            write_uses_on(conn, facts)

        class Rollback(Exception):
            pass

        with pytest.raises(Rollback), _leading(store, token) as conn:
            write_uses_on(conn, facts)
            assert set(conn.execute(select(payload_uses_table)).tuples()) == facts
            raise Rollback
        assert not owner_uses(ledger_db, "RUN", token.run_id)
        fresh = RunPayloadStore.resume(ledger_db, binding=store.binding, token=token)
        key = next(iter(content))
        for reader in (store, fresh):
            with pytest.raises(PayloadNotFoundError):
                reader.read_registered(key, declared=False)
        assert not owner_uses(ledger_db, "RUN", token.run_id)
        assert store.settle_staged() == (count, 0)
        assert owner_uses(ledger_db, "RUN", token.run_id) == facts
        assert {key: fresh.retrieve(key) for key in content} == content
        assert store.settle_staged() == (0, 0)

    def test_damaged_member_prevents_entire_settlement(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        content = {sha256(data).hexdigest(): data for data in (b"first", b"second")}
        store.verify(tuple(content), content=content)
        _file(store.binding, max(content)).write_bytes(b"damaged")
        with pytest.raises(IntegrityError):
            store.settle_staged()
        assert not owner_uses(ledger_db, "RUN", token.run_id)

    def test_lost_reply_confirms_exact_set_once(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        content = {sha256(data).hexdigest(): data for data in (b"one", b"two")}
        store.verify(tuple(content), content=content)
        replies = []

        def lost() -> None:
            replies.append("committed")
            raise DBAPIError(None, None, OSError("lost reply"), connection_invalidated=True)

        with at_owner_commit(ledger_db, lost, after=True):
            assert store.settle_staged() == (2, 0)
        assert replies == ["committed"]
        assert owner_uses(ledger_db, "RUN", token.run_id) == {
            (store.binding.namespace, "RUN", token.run_id, "CONTENT", "", key) for key in content
        }


class TestSQLiteAttempts(AttemptCases):
    @pytest.mark.timing_sensitive
    @pytest.mark.parametrize("point", ["staged", "registered", "commit", "committed"])
    def test_process_loss_on_either_side_of_commit(self, ledger_db: LandscapeDB, tmp_path: Path, point: str) -> None:
        store, token = _leader(ledger_db, tmp_path)
        process = multiprocessing.get_context("spawn").Process(
            target=_die_at, args=(str(ledger_db.engine.url), store.binding, token, point)
        )
        process.start()
        try:
            process.join(timeout=30)
            assert process.exitcode == 73
        finally:
            if process.is_alive():
                process.kill()
                process.join()
        key = sha256(_FLIGHT).hexdigest()
        assert _file(store.binding, key).read_bytes() == _FLIGHT
        expected = {(store.binding.namespace, "RUN", token.run_id, "CONTENT", "", key)} if point == "committed" else set()
        assert owner_uses(ledger_db, "RUN", token.run_id) == expected
        fresh = RunPayloadStore.resume(ledger_db, binding=store.binding, token=token)
        assert fresh.exists(key) == bool(expected)

    def test_site_read_and_insert_work_stays_bounded(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)

        def fact(i: int) -> PayloadUse:
            return PayloadUse(store.binding.namespace, "RUN", token.run_id, "CONTENT", f"{i:064x}" + "a" * 64, X)

        with _leading(store, token) as conn:
            write_uses_on(conn, [fact(0)])
            costs = []
            for start, end in ((1, 100), (101, 2500)):
                write_uses_on(conn, [fact(i) for i in range(start, end)])
                with _sqlite_work(conn) as work:
                    assert sites_on(conn, namespace=store.binding.namespace, run_id=token.run_id, prefixes=("0" * 64, "f" * 64)) == {
                        fact(0)
                    }
                    write_uses_on(conn, [fact(end)])
                costs.append(work.steps)
            assert 0 < costs[1] < 2 * costs[0], costs
