"""Only a committed invalidation or an expirable direct RUN can advance cleanup."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.payload_admission import ClaimRequest, PendingAttempt
from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadHolderState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.payload_ledger import authority, cleanup
from elspeth.core.payload_ledger.attempts import abort_on, claim_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import expire_leader_seat
from tests.unit.core.payload_ledger.test_arbitration import purge, writer
from tests.unit.core.payload_ledger.test_permit import _begin, _cancel, _stage
from tests.unit.core.payload_ledger.test_runtime import promoted, staged


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _pending(store: RunPayloadStore) -> PendingAttempt:
    with store.db.write_connection() as conn:
        return claim_on(conn, store.binding, store.authority, attempt_id=uuid4().hex, members=(ClaimRequest("a" * 64, True),))


def _future(conn: Connection) -> datetime:
    return read_landscape_decision_time(conn) + timedelta(hours=1)


class CleanupCases:
    def test_nomination_alone_cannot_expire_a_live_reservation(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = staged(ledger_db, tmp_path)
        _pending(context.store)
        monkeypatch.setattr(cleanup, "read_landscape_decision_time", _future)
        with purge(ledger_db, context.store.binding) as scope, pytest.raises(PayloadAuthorityError, match="expired"):
            cleanup.expire_staging(scope, limit=1)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING
            assert conn.scalar(select(attempts.c.state)) == PayloadAttemptState.PENDING

    def test_unconfirmed_retirement_cannot_implicitly_reap_the_attempt(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = staged(ledger_db, tmp_path)
        _pending(context.store)
        monkeypatch.setattr(cleanup, "read_landscape_decision_time", _future)
        monkeypatch.setattr(authority, "read_landscape_decision_time", _future)
        with purge(ledger_db, context.store.binding) as scope:
            with patch.object(cleanup, "_registered_on", return_value=False), pytest.raises(PayloadCommitUnknown):
                cleanup.expire_staging(scope, limit=1)
            with scope.coordination_transaction(ledger_db.engine, read_only=True) as conn:
                assert conn.scalar(select(holders.c.state)) == PayloadHolderState.RETIRED
                assert conn.scalar(select(attempts.c.state)) == PayloadAttemptState.INVALIDATED
            assert cleanup.expire_staging(scope, limit=1) == 0
            with patch.object(cleanup, "_registered_on", side_effect=[True, False]), pytest.raises(PayloadCommitUnknown):
                cleanup.reap_invalidated(scope, limit=1)
            assert cleanup.reap_invalidated(scope, limit=1) == 0
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(attempts.c.state)) == PayloadAttemptState.REAPED

    def test_reap_only_after_a_committed_takeover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        leader = promoted(context)
        active = context.activate(token=leader)
        stale = _pending(active)
        expire_leader_seat(ledger_db, leader.run_id)
        with purge(ledger_db, active.binding) as scope:
            assert cleanup.reap_invalidated(scope, limit=2) == 0
            assert cleanup.expire_staging(scope, limit=2) == 0
        with fenced_leader_transaction(ledger_db.engine, token=leader, window_seconds=60, verb="renew") as conn:
            assert conn.scalar(select(attempts.c.state)) == PayloadAttemptState.PENDING
        expire_leader_seat(ledger_db, leader.run_id)
        successor = RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
            run_id=leader.run_id,
            worker_id=mint_worker_id(leader.run_id),
            window_seconds=60,
            entry_point="resume",
            payload_binding=active.binding,
        )
        fresh = _pending(RunPayloadStore.resume(ledger_db, binding=active.binding, token=successor))
        with purge(ledger_db, active.binding) as scope:
            assert cleanup.reap_invalidated(scope, limit=2) == 1
            assert cleanup.reap_invalidated(scope, limit=2) == 0
        with ledger_db.read_only_connection() as conn:
            states = dict(conn.execute(select(attempts.c.attempt_id, attempts.c.state)).tuples().all())
            assert states == {stale.attempt_id: PayloadAttemptState.REAPED, fresh.attempt_id: PayloadAttemptState.PENDING}
            for witness in (acquisitions, claims):
                ends = dict(conn.execute(select(witness.c.attempt_id, witness.c.protection_ended_by)).tuples().all())
                assert ends[stale.attempt_id] is not None and ends[fresh.attempt_id] is None

    def test_only_expired_direct_runs_are_retired_in_bounded_pages(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        web = _stage(ledger_db, tmp_path)
        _pending(web.store)
        for run_id in ("first", "second"):
            direct = staged(ledger_db, tmp_path, run_id=run_id)
            direct.store.store(b"sealed")
            _pending(direct.store)
        with purge(ledger_db, web.store.binding) as scope:
            assert cleanup.expire_staging(scope, limit=1) == 0
            monkeypatch.setattr(cleanup, "read_landscape_decision_time", _future)
            monkeypatch.setattr(authority, "read_landscape_decision_time", _future)
            for _ in range(2):
                assert cleanup.expire_staging(scope, limit=1) == 1
            assert cleanup.expire_staging(scope, limit=1) == 0
            with scope.coordination_transaction(ledger_db.engine, read_only=True) as conn:
                assert conn.scalars(
                    select(attempts.c.state).where(attempts.c.holder_id != web.run_id).order_by(attempts.c.state)
                ).all() == [
                    PayloadAttemptState.INVALIDATED,
                    PayloadAttemptState.INVALIDATED,
                    PayloadAttemptState.RETIRED,
                    PayloadAttemptState.RETIRED,
                ]
                assert conn.scalar(select(holders.c.state).where(holders.c.holder_id == web.run_id)) == PayloadHolderState.STAGING
            assert cleanup.reap_invalidated(scope, limit=1) == 1
            assert cleanup.reap_invalidated(scope, limit=1) == 1
            assert cleanup.reap_invalidated(scope, limit=1) == 0
        assert _cancel(ledger_db, tmp_path).staging == web.admission.staging

    def test_prepared_admission_survives_cleanup(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        web = _stage(ledger_db, tmp_path)
        _begin(web)
        monkeypatch.setattr(cleanup, "read_landscape_decision_time", _future)
        with purge(ledger_db, web.store.binding) as scope:
            assert cleanup.expire_staging(scope, limit=1) == 0
        assert _stage(ledger_db, tmp_path).admission == web.admission

    def test_rolled_back_invalidation_and_nonexclusive_scopes_never_reap(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        pending = _pending(context.store)
        binding = context.store.binding
        with ledger_db.write_connection() as conn:
            abort_on(conn, binding, pending, disposition_id="aborted")
            conn.rollback()
        with writer(ledger_db, binding) as shared, pytest.raises(PayloadLedgerError):
            cleanup.reap_invalidated(shared, limit=1)
        with purge(ledger_db, binding) as scope:
            assert cleanup.reap_invalidated(scope, limit=1) == 0
            for limit in (0, True, scope.batch_limit + 1):
                with pytest.raises(PayloadLedgerError):
                    cleanup.reap_invalidated(scope, limit=limit)
                with pytest.raises(PayloadLedgerError):
                    cleanup.expire_staging(scope, limit=limit)
        with pytest.raises(PayloadLedgerError):
            cleanup.expire_staging(scope, limit=1)


class TestSQLiteCleanup(CleanupCases):
    """Exercise the embedded Landscape in an isolated payload directory."""
