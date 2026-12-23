"""Real files at the durable acquisition and held-read boundaries."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.payload_admission import AcquiredMember, PayloadAdmissionError, PendingAttempt, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import ReopenPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import PayloadAttemptState, payload_attempts_table, payload_quarantine_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import discrepancy, files
from elspeth.core.payload_ledger import store as module
from elspeth.core.payload_ledger.admission import admit_run_on, resolve_run_authority_on
from elspeth.core.payload_ledger.attempts import matches_attempt_on
from elspeth.core.payload_ledger.authority import retire_staging_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.liveness import NestedAcquisitionError
from elspeth.core.payload_ledger.store import LedgerStore
from tests.unit.core.payload_ledger.test_admission import _PERMIT, _RUN, _header, _reserve, _seat
from tests.unit.core.payload_ledger.test_arbitration import limits

_DATA = b"fresh independent payload"
_KEY = hashlib.sha256(_DATA).hexdigest()
_POLICY = ReopenPolicy(shared=False, max_reopens=2, retry_seconds=0, budget_seconds=1)


@pytest.fixture(name="ledger_db")
def sqlite_ledger(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _store(db: LandscapeDB, root: Path) -> LedgerStore:
    reservation = _reserve(db, root)
    return LedgerStore(db, reservation.binding, reservation.staging, limits=limits(), reopen_policy=_POLICY, max_members=4)


def _path(store: LedgerStore) -> Path:
    return store.binding.root / _KEY[:2] / _KEY


class StoreCases:
    def test_install_hit_adopt_and_held_read(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)

        verify = files.verify_member
        seen = []

        def observe(
            binding: PayloadBinding, pending: PendingAttempt, member: AcquiredMember, *, policy: ReopenPolicy, content: bytes | None
        ) -> VerifiedMember:
            require_no_active_transaction(ledger_db.engine)
            with ledger_db.connection() as conn:
                assert matches_attempt_on(conn, binding, pending)
            seen.append((pending.attempt_id, member.temp_id))
            return verify(binding, pending, member, policy=policy, content=content)

        with patch.object(files, "verify_member", side_effect=observe):
            first = store.acquire(_DATA, deadline=monotonic() + 10)
            inode = _path(store).stat().st_ino
            hit = store.acquire(_DATA, deadline=monotonic() + 10)
            adopted = store.adopt(_KEY, deadline=monotonic() + 10)
        assert [first.attempt_id, hit.attempt_id, adopted.attempt_id] == [attempt for attempt, _ in seen]
        assert len({attempt for attempt, _ in seen}) == 3
        assert seen[0][1] and seen[1][1] and seen[0][1] != seen[1][1] and seen[2][1] is None
        assert _path(store).stat().st_ino == inode
        assert _path(store).read_bytes() == _DATA
        with patch("fcntl.flock", side_effect=AssertionError("held reads acquire no flock")):
            for sealed in (first, hit, adopted):
                with ledger_db.connection() as conn:
                    assert matches_attempt_on(conn, store.binding, sealed)
                # The first install carries the digest as its receipt; later attempts keep it.
                assert sealed.members[0].byte_receipt == _KEY
                assert store.read_held(sealed, _KEY) == _DATA
                assert store.read_held(sealed, _KEY, max_bytes=len(_DATA) - 1) is None

    def test_bounded_mixed_manifest(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        store.acquire(_DATA, deadline=monotonic() + 10)
        sealed = store.acquire_many(supplied=(b"x", b"x", b""), adopt=(_KEY,), deadline=monotonic() + 10)
        assert len(sealed.members) == 3
        for content in (b"x", _DATA, b""):
            assert store.read_held(sealed, hashlib.sha256(content).hexdigest()) == content
        with pytest.raises(PayloadLedgerError):
            store.acquire_many(supplied=(b"x",) * 5, adopt=(), deadline=monotonic() + 10)
        with pytest.raises(PayloadLedgerError):
            store.acquire_many(supplied=(), adopt=(), deadline=monotonic() + 10)

    def test_nested_use_precedes_io(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        sealed = store.acquire(_DATA, deadline=monotonic() + 10)
        with ledger_db.connection(), patch.object(files, "read_held") as read, patch.object(files, "verify_member") as verify:
            with pytest.raises(NestedAcquisitionError):
                store.read_held(sealed, _KEY)
            with pytest.raises(NestedAcquisitionError):
                store.acquire(_DATA, deadline=monotonic() + 10)
            with pytest.raises(NestedAcquisitionError):
                store.adopt(_KEY, deadline=monotonic() + 10)
            read.assert_not_called()
            verify.assert_not_called()

    @pytest.mark.parametrize("missing", [False, True])
    def test_a_wrong_receipt_gets_no_content_and_records_nothing(self, ledger_db: LandscapeDB, tmp_path: Path, missing: bool) -> None:
        store = _store(ledger_db, tmp_path)
        sealed = store.acquire(_DATA, deadline=monotonic() + 10)
        foreign = replace(sealed, members=(replace(sealed.members[0], byte_receipt="wrong"),))
        if missing:
            _path(store).unlink()
        with (
            patch.object(LedgerStore, "_record_miss") as record,
            pytest.raises(PayloadLedgerError, match="No matching live payload seal"),
        ):
            store.read_held(foreign, _KEY)
        record.assert_not_called()
        with patch.object(files, "read_held") as read, pytest.raises(PayloadLedgerError):
            store.read_held(sealed, "a" * 64)
        read.assert_not_called()

    @pytest.mark.parametrize("phase", [PendingAttempt, SealedAttempt])
    def test_unknown_decision_stops_without_retry(self, ledger_db: LandscapeDB, tmp_path: Path, phase: type) -> None:
        store = _store(ledger_db, tmp_path)
        matches = module.matches_attempt_on

        def missing(conn: Connection, binding: PayloadBinding, handle: PendingAttempt | SealedAttempt) -> bool:
            if isinstance(handle, phase):
                handle = replace(handle, authority=replace(handle.authority, reservation_id="a" * 32))
            return matches(conn, binding, handle)

        with patch.object(module, "matches_attempt_on", side_effect=missing), pytest.raises(PayloadCommitUnknown):
            store.acquire(_DATA, deadline=monotonic() + 10)
        assert _path(store).exists() is (phase is SealedAttempt)
        with ledger_db.connection() as conn:
            state = conn.execute(select(payload_attempts_table.c.state)).scalar_one()
            assert state == (PayloadAttemptState.PENDING if phase is PendingAttempt else PayloadAttemptState.SEALED)

    def test_corruption_aborts_only_its_own_attempt(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        sealed = store.acquire(_DATA, deadline=monotonic() + 10)
        _path(store).write_bytes(b"wrong bytes")
        with pytest.raises(IntegrityError):
            store.acquire(_DATA, deadline=monotonic() + 10)
        assert _path(store).read_bytes() == b"wrong bytes"
        with ledger_db.connection() as conn:
            attempts = conn.execute(select(payload_attempts_table)).all()
            assert len(attempts) == 2
            for attempt in attempts:
                if attempt.attempt_id == sealed.attempt_id:
                    assert attempt.state == PayloadAttemptState.SEALED
                else:
                    assert attempt.state == PayloadAttemptState.INVALIDATED
                    assert attempt.disposition_id is not None

    def test_missing_name_repaired_under_new_attempt_after_committed_observation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        first = store.acquire(_DATA, deadline=monotonic() + 10)
        _path(store).unlink()
        repair = files.repair_member

        def observed(binding, pending, member, **kwargs):
            require_no_active_transaction(ledger_db.engine)
            observation = kwargs["observation"]
            with ledger_db.connection() as conn:
                assert conn.execute(select(payload_quarantine_table.c.original_event_id)).scalar_one() == observation.event_id
                observed_attempt = conn.execute(
                    select(payload_attempts_table).where(payload_attempts_table.c.attempt_id == observation.attempt_id)
                ).one()
                assert observed_attempt.state == PayloadAttemptState.INVALIDATED
                assert observed_attempt.attempt_id != pending.attempt_id
            return repair(binding, pending, member, **kwargs)

        with patch.object(files, "repair_member", side_effect=observed) as install:
            repaired = store.acquire(_DATA, deadline=monotonic() + 10)
            assert install.call_count == 1
        assert repaired.members[0].byte_receipt == first.members[0].byte_receipt
        assert repaired.members[0].incarnation == first.members[0].incarnation
        assert len(repaired.members[0].quarantine_ids) == 1
        assert store.read_held(repaired, _KEY) == _DATA

    @pytest.mark.parametrize("shared", [True, False])
    def test_read_misses_are_committed_under_the_exact_live_hold(self, ledger_db: LandscapeDB, tmp_path: Path, shared: bool) -> None:
        store = replace(_store(ledger_db, tmp_path), reopen_policy=replace(_POLICY, shared=shared))
        sealed = store.acquire(_DATA, deadline=monotonic() + 10)
        _path(store).unlink()
        error = files.PayloadUnavailableError if shared else files.MissingPayloadError
        for _ in range(2):
            with pytest.raises(error) as missed, patch("fcntl.flock", side_effect=AssertionError("held miss may not acquire flock")):
                store.read_held(sealed, _KEY)
            observation = missed.value.observation
            assert observation is not None
            assert observation.kind == (files.MissKind.VISIBILITY if shared else files.MissKind.MISSING)
            with ledger_db.connection() as conn:
                assert discrepancy.matches_observation_on(conn, store.binding, observation)

    def test_no_repair_after_unconfirmed_observation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        store.acquire(_DATA, deadline=monotonic() + 10)
        _path(store).unlink()
        with (
            patch.object(discrepancy, "matches_observation_on", return_value=False),
            patch.object(files, "repair_member", side_effect=AssertionError("unconfirmed repair")),
            pytest.raises(PayloadCommitUnknown),
        ):
            store.acquire(_DATA, deadline=monotonic() + 10)
        assert not _path(store).exists()

    def test_adoption_cannot_install_a_missing_name(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        store.acquire(_DATA, deadline=monotonic() + 10)
        _path(store).unlink()
        with (
            patch.object(files, "repair_member", side_effect=AssertionError("absent borrowed content")),
            pytest.raises(files.MissingPayloadError),
        ):
            store.adopt(_KEY, deadline=monotonic() + 10)
        with ledger_db.connection() as conn:
            assert conn.execute(select(payload_quarantine_table.c.original_event_id)).scalar_one()
        assert not _path(store).exists()
        repaired = store.acquire(_DATA, deadline=monotonic() + 10)
        assert len(repaired.members[0].quarantine_ids) == 2
        assert store.read_held(repaired, _KEY) == _DATA

    def test_lost_hold_during_read_is_not_returned(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        sealed = store.acquire(_DATA, deadline=monotonic() + 10)
        read = files.read_held

        def competing_retirement(binding: PayloadBinding, member: VerifiedMember, **kwargs) -> bytes | None:
            require_no_active_transaction(ledger_db.engine)
            content = read(binding, member, **kwargs)
            with ledger_db.write_connection() as conn:
                retire_staging_on(conn, binding, store.authority, retirement_id="retirement")
            return content

        with patch.object(files, "read_held", side_effect=competing_retirement), pytest.raises(PayloadLedgerError):
            store.read_held(sealed, _KEY)

    def test_active_run_requires_the_prepared_header_and_permit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:

        reservation = _reserve(ledger_db, tmp_path, permit=_PERMIT)
        coordinator = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=reservation, permit=_PERMIT) as result:
            _header(conn, result)
            token = _seat(conn, coordinator)
        with ledger_db.write_connection() as conn:
            authority = resolve_run_authority_on(conn, reservation.binding, token=token, prepared_permit=_PERMIT)
        store = LedgerStore(ledger_db, reservation.binding, authority, limits=limits(), reopen_policy=_POLICY, max_members=4)
        with pytest.raises(PayloadAdmissionError):
            store.acquire(_DATA, deadline=monotonic() + 10)
        resumed = replace(store, prepared_permit=_PERMIT)
        sealed = resumed.acquire(_DATA, deadline=monotonic() + 10)
        assert resumed.read_held(sealed, _KEY) == _DATA


class TestSQLiteStore(StoreCases):
    @pytest.mark.parametrize("window", [0, -1, float("inf"), float("nan"), True])
    def test_invalid_leader_windows_refused_before_use(self, ledger_db: LandscapeDB, tmp_path: Path, window: float) -> None:
        store = _store(ledger_db, tmp_path)
        with pytest.raises(PayloadLedgerError):
            replace(store, window_seconds=window)
