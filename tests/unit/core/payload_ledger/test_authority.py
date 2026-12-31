"""Every use requires the exact current run and worker."""

from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import select

from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.payload_ledger.uses import PayloadUse
from tests.fixtures.landscape import expire_leader_seat, make_factory
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import _RUN, promoted, staged
from tests.helpers.payload_writes import owner_uses


class AuthorityCases:
    def test_wrong_run_worker_epoch_or_owner(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        ctx = staged(ledger_db, tmp_path)
        token = promoted(ctx)
        store = ctx.activate(token=token)
        for change in ("worker_id", "run_id"):
            with pytest.raises(PayloadAuthorityError):
                replace(store.authority, **{change: "other"})
        for epoch in (True, 0, token.leader_epoch + 1):
            with pytest.raises(PayloadAuthorityError):
                replace(store.authority, seat_epoch=epoch)
        with pytest.raises(PayloadAuthorityError):
            replace(store.authority, token=cast(CoordinationToken, token.membership))
        with pytest.raises(PayloadAdmissionError):
            ctx.activate(token=replace(token, run_id="wrong"))
        ledger = LedgerStore(ledger_db, store.binding, store.authority, store.policy)
        use = PayloadUse(store.binding.namespace, "RUN", _RUN, "CONTENT", "", "a" * 64)
        for wrong in (use._replace(namespace="other"), use._replace(owner_id="other"), use._replace(owner_kind="GRANT")):
            with pytest.raises(PayloadAuthorityError, match="owner"):
                ledger.register((use, wrong))
        assert not owner_uses(ledger_db, "RUN", _RUN)

    def test_replayed_request_cannot_change_owner(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        ctx = staged(ledger_db, tmp_path)
        token = promoted(ctx)
        req = ctx.admission
        for changed in (replace(req, request_id="other"), replace(req, staging=replace(req.staging, worker_id="other"))):
            with pytest.raises(PayloadAdmissionError):
                RunPayloadStore.resume(ledger_db, binding=req.binding, token=token, expected=changed)
        with pytest.raises(PayloadAdmissionError):
            ctx.store.store(b"late")
        with ledger_db.read_only_connection() as conn:
            assert conn.scalars(select(runs_table.c.payload_admission_hash)).all() == [req.fingerprint()]

    def test_live_leader_can_renew_but_cannot_outlive_takeover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        ctx = staged(ledger_db, tmp_path)
        token = promoted(ctx)
        old = ctx.activate(token=token)
        expire_leader_seat(ledger_db, _RUN)
        key = old.store(b"renewed")
        expire_leader_seat(ledger_db, _RUN)
        coord = make_factory(ledger_db).run_coordination
        successor = coord.acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=80, entry_point="resume", payload_binding=old.binding
        )
        assert successor.leader_epoch == token.leader_epoch + 1
        current = ctx.activate(token=successor)
        assert current.retrieve(key) == b"renewed"
        with pytest.raises(PayloadAuthorityError):
            old.retrieve(key)
        with pytest.raises(PayloadAuthorityError):
            old.store(b"stale")
        coord.depart_worker(member_token=successor.membership)
        with pytest.raises(PayloadAuthorityError):
            current.retrieve(key)
        assert owner_uses(ledger_db, "RUN", _RUN) == {(old.binding.namespace, "RUN", _RUN, "CONTENT", "", key)}


class TestSQLiteAuthority(AuthorityCases):
    """File-backed SQLite."""
