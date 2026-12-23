"""Independent payload claims, seal coverage and exact cleanup on both backends."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import Connection, CursorResult, Update, event, select

from elspeth.contracts.payload_admission import AcquiredMember, ClaimRequest, PendingAttempt, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    PayloadAttemptError,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadUnregisteredError,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import PayloadAuditEventKind, PayloadDigestState, PayloadHolderState
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as quarantine_links
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_manifest_members_table as manifest
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.payload_ledger import authority as authority_module
from elspeth.core.payload_ledger.attempts import abort_on, claim_on, matches_attempt_on, reap_on, require_seal_on, require_seals_on, seal_on
from elspeth.core.payload_ledger.authority import reserve_holder_on, retire_staging_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.fixtures.landscape import expire_leader_seat
from tests.unit.core.landscape.payload_ledger_cases import _EPOCH

X = "1" * 64
Z = "2" * 64


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


@pytest.fixture
def ignore_second_claim(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_second BEFORE INSERT ON payload_claims WHEN NEW.sha256 LIKE '2%' BEGIN SELECT RAISE(IGNORE); END"
        )


@pytest.fixture
def ignore_seal(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_seal BEFORE UPDATE ON payload_attempts WHEN NEW.state = 'SEALED' BEGIN SELECT RAISE(IGNORE); END"
        )


@dataclass(frozen=True)
class _Ledger:
    db: LandscapeDB
    binding: PayloadBinding
    authority: PayloadAuthority

    def claim(self, *digests: str, supplied: bool = True) -> PendingAttempt:
        with self.db.write_connection() as conn:
            return claim_on(
                conn,
                self.binding,
                self.authority,
                attempt_id=uuid4().hex,
                members=tuple(ClaimRequest(sha256, supplied) for sha256 in digests),
            )

    def seal(self, pending: PendingAttempt, receipt: str = "verified") -> SealedAttempt:
        with self.db.write_connection() as conn:
            return seal_on(
                conn,
                self.binding,
                pending,
                verified=tuple(VerifiedMember.for_attempt(pending, m, byte_receipt=receipt) for m in pending.members),
            )


def _quarantine(conn: Connection, binding: PayloadBinding, digest: str) -> str:
    event_id = uuid4().hex
    conn.execute(
        events.insert().values(
            event_id=event_id,
            namespace=binding.namespace,
            sha256=digest,
            event_kind=PayloadAuditEventKind.DISCREPANCY,
            operation_id="verify",
            actor_id="worker",
            recorded_at=read_landscape_decision_time(conn),
            evidence_json="{}",
        )
    )
    conn.execute(quarantine.insert().values(original_event_id=event_id, namespace=binding.namespace, sha256=digest))
    return event_id


class AttemptCases:
    @pytest.fixture
    def ledger(self, ledger_db: LandscapeDB, tmp_path: Path) -> _Ledger:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn:
            authority = reserve_holder_on(
                conn,
                binding,
                kind=PayloadHolderKind.RUN,
                holder_id="owner",
                owner_id="worker",
                request_id="reservation",
                expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
            )
        return _Ledger(ledger_db, binding, authority)

    @pytest.mark.parametrize("seal_first", [True, False], ids=["success-then-abort", "abort-then-success"])
    def test_independent_attempts(self, ledger: _Ledger, seal_first: bool) -> None:
        a = ledger.claim(Z, X)
        b = ledger.claim(X)
        assert [m.sha256 for m in a.members] == [X, Z]
        temp_ids = {m.temp_id for m in a.members + b.members}
        assert None not in temp_ids and len(temp_ids) == 3
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                reap_on(conn, ledger.binding, attempt_id=a.attempt_id)
            with pytest.raises(PayloadAttemptError):
                abort_on(conn, ledger.binding, replace(a, attempt_id=b.attempt_id), disposition_id="wrong")
            assert set(conn.execute(select(claims.c.attempt_id, claims.c.sha256, claims.c.state))) == {
                (a.attempt_id, X, "PENDING"),
                (a.attempt_id, Z, "PENDING"),
                (b.attempt_id, X, "PENDING"),
            }

        if seal_first:
            sealed = ledger.seal(b)
            with ledger.db.write_connection() as conn:
                require_seal_on(conn, ledger.binding, sealed)
        with ledger.db.write_connection() as conn:
            abort_on(conn, ledger.binding, a, disposition_id="failed-z")
        with ledger.db.write_connection() as conn:
            reap_on(conn, ledger.binding, attempt_id=a.attempt_id)
            with pytest.raises(PayloadAttemptError):
                reap_on(conn, ledger.binding, attempt_id=b.attempt_id)
            assert set(conn.execute(select(digests.c.sha256, digests.c.protection_hint))) == {(X, 1), (Z, 0)}
            assert set(conn.scalars(select(acquisitions.c.temp_id))) == temp_ids
            assert conn.execute(select(attempts.c.state, attempts.c.disposition_id).where(attempts.c.attempt_id == a.attempt_id)).one() == (
                "REAPED",
                "failed-z",
            )
        with pytest.raises(PayloadAttemptError):
            ledger.seal(a)
        if not seal_first:
            sealed = ledger.seal(b)
        with ledger.db.write_connection() as conn:
            require_seal_on(conn, ledger.binding, sealed)
            with pytest.raises(PayloadAttemptError):
                abort_on(conn, ledger.binding, b, disposition_id="late")
            assert conn.execute(select(claims.c.state).where(claims.c.attempt_id == b.attempt_id)).scalar_one() == "SEALED"
            assert conn.execute(select(digests.c.byte_receipt).where(digests.c.sha256 == X)).scalar_one() == "verified"

    def test_first_durable_receipt_survives_competing_install_and_adoption(self, ledger: _Ledger) -> None:
        a = ledger.claim(X)
        b = ledger.claim(X)
        assert a.members[0].byte_receipt is b.members[0].byte_receipt is None
        with pytest.raises(PayloadAttemptError):
            ledger.claim(X, supplied=False)
        first = ledger.seal(b, "winner")
        second = ledger.seal(a, "later")
        borrower = ledger.claim(X, supplied=False)
        assert borrower.members[0].temp_id is None
        assert borrower.members[0].byte_receipt == "winner"
        with pytest.raises(PayloadAttemptError):
            ledger.seal(borrower, "different")
        third = ledger.seal(borrower, "winner")
        with ledger.db.write_connection() as conn:
            for sealed in (first, second, third):
                assert sealed.members == (VerifiedMember(X, 1, "winner", attempt_id=sealed.attempt_id, quarantine_ids=()),)
                require_seal_on(conn, ledger.binding, sealed)
            assert conn.scalars(select(acquisitions.c.byte_receipt)).all() == ["winner"] * 3
            assert conn.execute(select(digests.c.incarnation, digests.c.byte_receipt, digests.c.protection_hint)).one() == (1, "winner", 1)

    def test_claim_requires_a_fresh_attempt_and_exact_nonempty_manifest(self, ledger: _Ledger) -> None:
        with pytest.raises(PayloadAttemptError):
            ledger.claim()
        with pytest.raises(PayloadAttemptError):
            ledger.claim(X, X)
        with pytest.raises(PayloadAttemptError):
            ledger.claim(X, supplied=False)
        pending = ledger.claim(X)
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                claim_on(conn, ledger.binding, ledger.authority, attempt_id=pending.attempt_id, members=(ClaimRequest(Z, True),))
            assert conn.execute(select(manifest.c.sha256, manifest.c.supplied)).one() == (X, True)
            assert conn.scalars(select(digests.c.sha256)).all() == [X]

    def test_rechecks_authority_binding_and_exact_coverage(self, ledger: _Ledger) -> None:
        wrong_binding = replace(ledger.binding, store_id="different")
        wrong_authority = replace(ledger.authority, worker_id="another")
        pending = ledger.claim(X, Z)
        x, z = (VerifiedMember.for_attempt(pending, member, byte_receipt="verified") for member in pending.members)
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadBindingError):
                claim_on(conn, wrong_binding, ledger.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
            with pytest.raises(PayloadBindingError):
                seal_on(conn, wrong_binding, pending, verified=(x, z))
            with pytest.raises(PayloadAuthorityError):
                seal_on(conn, ledger.binding, replace(pending, authority=wrong_authority), verified=(x, z))
            with pytest.raises(PayloadAttemptError):
                changed = replace(pending.members[0], temp_id=uuid4().hex)
                seal_on(conn, ledger.binding, replace(pending, members=(changed, pending.members[1])), verified=(x, z))
            for evidence in ((), (x,), (z, z), (x, replace(z, incarnation=2)), (x, replace(z, sha256="3" * 64))):
                with pytest.raises(PayloadAttemptError):
                    seal_on(conn, ledger.binding, pending, verified=evidence)
            assert conn.scalars(select(digests.c.byte_receipt)).all() == [None, None]
            sealed = seal_on(conn, ledger.binding, pending, verified=(z, x))
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadBindingError):
                require_seal_on(conn, wrong_binding, sealed)
            with pytest.raises(PayloadAuthorityError):
                require_seal_on(conn, ledger.binding, replace(sealed, authority=wrong_authority))
            for changed_members in ((x,), (x, replace(z, byte_receipt="other")), (x, replace(z, incarnation=2))):
                with pytest.raises(PayloadAttemptError):
                    require_seal_on(conn, ledger.binding, replace(sealed, members=changed_members))
            require_seal_on(conn, ledger.binding, sealed)

    def test_every_seal_of_a_long_list_is_checked(self, ledger: _Ledger) -> None:
        seals = [ledger.seal(ledger.claim(f"{number:064x}")) for number in range(101)]
        stale = [replace(seal, members=(replace(seal.members[0], incarnation=2),)) for seal in seals]
        with ledger.db.write_connection() as conn:
            require_seals_on(conn, ledger.binding, seals[0].authority, seals)
            for place in (0, 50, 99, 100):
                with pytest.raises(PayloadAttemptError) as single:
                    require_seal_on(conn, ledger.binding, stale[place])
                with pytest.raises(PayloadAttemptError) as listed:
                    require_seals_on(conn, ledger.binding, seals[0].authority, [*seals[:place], stale[place], *seals[place + 1 :]])
                assert str(listed.value) == str(single.value)

    def test_new_install_on_deleted_only_and_no_borrow_before_receipt(self, ledger: _Ledger) -> None:
        with ledger.db.write_connection() as conn:
            conn.execute(_EPOCH.values(namespace=ledger.binding.namespace))
            conn.execute(
                digests.insert(),
                [
                    {
                        "namespace": ledger.binding.namespace,
                        "sha256": X,
                        "state": PayloadDigestState.DELETED,
                        "incarnation": 3,
                        "protection_hint": 0,
                        "purge_epoch": None,
                    },
                    {
                        "namespace": ledger.binding.namespace,
                        "sha256": Z,
                        "state": PayloadDigestState.DELETING,
                        "incarnation": 4,
                        "protection_hint": 0,
                        "purge_epoch": "epoch",
                    },
                ],
            )
        with pytest.raises(PayloadAttemptError):
            ledger.claim(X, supplied=False)
        with pytest.raises(PayloadAttemptError):
            ledger.claim(X, Z)
        pending = ledger.claim(X)
        assert pending.members[0].incarnation == 4
        assert pending.members[0].byte_receipt is None
        with pytest.raises(PayloadAttemptError):
            ledger.claim(X, supplied=False)
        assert ledger.seal(pending).members == (VerifiedMember(X, 4, "verified", attempt_id=pending.attempt_id, quarantine_ids=()),)
        with ledger.db.connection() as conn:
            assert set(conn.execute(select(digests.c.sha256, digests.c.state, digests.c.incarnation, digests.c.purge_epoch))) == {
                (X, "ACTIVE", 4, None),
                (Z, "DELETING", 4, "epoch"),
            }

    @pytest.mark.usefixtures("ignore_second_claim")
    def test_ignored_member_rolls_back_admission_inside_caller_transaction(self, ledger: _Ledger) -> None:
        with ledger.db.write_connection() as conn, pytest.raises(PayloadAttemptError):
            claim_on(conn, ledger.binding, ledger.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True), ClaimRequest(Z, True)))
        with ledger.db.connection() as conn:
            for table in (digests, attempts, manifest, acquisitions, claims, events):
                assert conn.execute(select(table)).first() is None
        # Positive control for the selective trigger.
        assert ledger.claim(X).members[0].sha256 == X

    @pytest.mark.usefixtures("ignore_seal")
    def test_ignored_outcome_rolls_back_every_member_receipt(self, ledger: _Ledger) -> None:
        pending = ledger.claim(X, Z)
        with ledger.db.write_connection() as conn, pytest.raises(PayloadAttemptError):
            seal_on(
                conn,
                ledger.binding,
                pending,
                verified=(
                    VerifiedMember.for_attempt(pending, pending.members[0], byte_receipt="one"),
                    VerifiedMember.for_attempt(pending, pending.members[1], byte_receipt="two"),
                ),
            )
        with ledger.db.connection() as conn:
            assert conn.scalars(select(attempts.c.state)).all() == ["PENDING"]
            assert conn.scalars(select(claims.c.state)).all() == ["PENDING"] * 2
            assert conn.scalars(select(acquisitions.c.byte_receipt)).all() == [None, None]
            assert conn.scalars(select(digests.c.byte_receipt)).all() == [None, None]
            assert len(conn.scalars(select(events.c.event_id)).all()) == 2

    def test_caller_alone_owns_transaction(self, ledger: _Ledger) -> None:
        with ledger.db.engine.connect() as conn:
            with pytest.raises(PayloadLedgerError, match="write transaction"):
                claim_on(conn, ledger.binding, ledger.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
            assert not conn.in_transaction()
        with pytest.raises(RuntimeError, match="caller rollback"), ledger.db.write_connection() as conn:
            claim_on(conn, ledger.binding, ledger.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
            raise RuntimeError("caller rollback")
        with ledger.db.connection() as conn:
            assert conn.execute(select(attempts)).first() is None
            assert conn.execute(select(digests)).first() is None

    def test_quarantine_blocks_fresh_and_revived_installs(self, ledger: _Ledger) -> None:
        with ledger.db.write_connection() as conn:
            _quarantine(conn, ledger.binding, X)
            _quarantine(conn, ledger.binding, Z)
            conn.execute(
                digests.insert().values(namespace=ledger.binding.namespace, sha256=Z, state="DELETED", incarnation=3, protection_hint=0)
            )
        for sha256 in (X, Z):
            with pytest.raises(PayloadAttemptError, match="quarantined"):
                ledger.claim(sha256)
        with ledger.db.connection() as conn:
            assert conn.execute(select(digests.c.sha256, digests.c.state, digests.c.incarnation)).one() == (Z, "DELETED", 3)
            assert conn.execute(select(attempts)).first() is None

    def test_earlier_seal_cannot_verify_a_later_borrower_after_discrepancy(self, ledger: _Ledger) -> None:
        original = ledger.seal(ledger.claim(X))
        with ledger.db.write_connection() as conn:
            _quarantine(conn, ledger.binding, X)
        borrower = ledger.claim(X, supplied=False)
        assert borrower.members[0].byte_receipt == original.members[0].byte_receipt
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                seal_on(conn, ledger.binding, borrower, verified=original.members)
            with pytest.raises(PayloadAttemptError):
                seal_on(conn, ledger.binding, borrower, verified=(replace(original.members[0], attempt_id=borrower.attempt_id),))
            with pytest.raises(PayloadAttemptError):
                seal_on(
                    conn,
                    ledger.binding,
                    borrower,
                    verified=(replace(original.members[0], quarantine_ids=borrower.members[0].quarantine_ids),),
                )
            with pytest.raises(PayloadAttemptError):
                omitted = replace(borrower, members=(replace(borrower.members[0], quarantine_ids=()),))
                seal_on(conn, ledger.binding, omitted, verified=(replace(original.members[0], attempt_id=borrower.attempt_id),))
        current = ledger.seal(borrower)
        with ledger.db.write_connection() as conn:
            require_seal_on(conn, ledger.binding, current)

    def test_quarantine_requires_the_exact_unresolved_link_for_adoption_and_publication(self, ledger: _Ledger) -> None:
        original = ledger.seal(ledger.claim(X))
        before = ledger.claim(X, supplied=False)
        with ledger.db.write_connection() as conn:
            link = _quarantine(conn, ledger.binding, X)
        with pytest.raises(PayloadAttemptError):
            ledger.seal(before)
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                require_seal_on(conn, ledger.binding, original)
            abort_on(conn, ledger.binding, before, disposition_id="changed")
        linked = ledger.claim(X, supplied=False)
        accepted = ledger.seal(linked)
        with ledger.db.write_connection() as conn:
            require_seal_on(conn, ledger.binding, accepted)
            assert (
                conn.scalar(select(quarantine_links.c.original_event_id).where(quarantine_links.c.attempt_id == linked.attempt_id)) == link
            )
            second = _quarantine(conn, ledger.binding, X)
        with ledger.db.write_connection() as conn, pytest.raises(PayloadAttemptError):
            require_seal_on(conn, ledger.binding, accepted)
        current = ledger.seal(ledger.claim(X))
        with ledger.db.write_connection() as conn:
            assert set(
                conn.scalars(select(quarantine_links.c.original_event_id).where(quarantine_links.c.attempt_id == current.attempt_id))
            ) == {
                link,
                second,
            }
            require_seal_on(conn, ledger.binding, current)

    def test_slow_unopposed_leader_keeps_pending_protection_through_renewal(self, ledger: _Ledger) -> None:
        from elspeth.contracts.payload_admission import RunPayloadAdmission
        from elspeth.contracts.payload_identity import PayloadRunMode
        from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
        from elspeth.core.landscape.schema import runs_table
        from elspeth.core.payload_ledger.admission import admit_run_on
        from tests.unit.core.payload_ledger.test_admission import _header, _seat

        run_id = ledger.authority.holder.holder_id
        admission = RunPayloadAdmission(ledger.binding, ledger.authority, "reservation", (), PayloadRunMode.RUNNABLE)
        with ledger.db.write_connection() as conn, admit_run_on(conn, run_id=run_id, admission=admission, permit=None) as created:
            _header(conn, created, run_id=run_id, permit=None)
            token = _seat(conn, RunCoordinationRepository(ledger.db.engine), run_id=run_id)
        leader = PayloadAuthority(
            ledger.authority.holder, token.worker_id, token.leader_epoch, token=token, reservation_id=ledger.authority.reservation_id
        )
        with fenced_leader_transaction(ledger.db.engine, token=token, window_seconds=80, verb="claim") as conn:
            pending = claim_on(conn, ledger.binding, leader, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
        expire_leader_seat(ledger.db, run_id)
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                reap_on(conn, ledger.binding, attempt_id=pending.attempt_id)
            assert conn.scalars(select(attempts.c.state)).all() == ["PENDING"]
            assert conn.scalars(select(digests.c.protection_hint)).all() == [1]
        with fenced_leader_transaction(ledger.db.engine, token=token, window_seconds=80, verb="seal") as conn:
            sealed = seal_on(
                conn, ledger.binding, pending, verified=(VerifiedMember.for_attempt(pending, pending.members[0], byte_receipt="verified"),)
            )
        with fenced_leader_transaction(ledger.db.engine, token=token, window_seconds=80, verb="publish") as conn:
            require_seal_on(conn, ledger.binding, sealed)
            conn.execute(
                runs_table.update().where(runs_table.c.run_id == run_id).values(payloads_purged_at=read_landscape_decision_time(conn))
            )
            with pytest.raises(PayloadAuthorityError, match="unmarked"):
                require_seal_on(conn, ledger.binding, sealed)

    def test_active_share_cannot_expand_its_acquisition(self, ledger: _Ledger) -> None:
        with ledger.db.write_connection() as conn:
            share = reserve_holder_on(
                conn,
                ledger.binding,
                kind=PayloadHolderKind.SHARE,
                holder_id="s",
                owner_id="worker",
                request_id="grant",
                expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
            )
            conn.execute(holders.update().where(holders.c.holder_id == "s").values(state=PayloadHolderState.ACTIVE))
            with pytest.raises(PayloadAttemptError, match="staging"):
                claim_on(conn, ledger.binding, share, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
            assert conn.scalar(select(attempts.c.attempt_id)) is None

    def test_many_members_seal_as_one_or_none(self, ledger: _Ledger) -> None:
        keys = tuple(f"{i:064x}" for i in range(201))
        pending = ledger.claim(*reversed(keys))
        proofs = tuple(VerifiedMember.for_attempt(pending, m, byte_receipt=m.temp_id) for m in pending.members if m.temp_id is not None)
        assert len(proofs) == len(keys)
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                seal_on(conn, ledger.binding, pending, verified=proofs[:-1])
            assert conn.scalars(select(claims.c.state)).all() == ["PENDING"] * len(keys)
            sealed = seal_on(conn, ledger.binding, pending, verified=proofs)
        with ledger.db.write_connection() as conn:
            require_seal_on(conn, ledger.binding, sealed)
            assert conn.scalars(select(acquisitions.c.byte_receipt).order_by(acquisitions.c.sha256)).all() == [
                p.byte_receipt for p in proofs
            ]
            assert conn.scalars(select(claims.c.state)).all() == ["SEALED"] * len(keys)

    def test_claims_cannot_be_shared_or_inferred_from_a_matching_manifest(self, ledger: _Ledger) -> None:
        # Plant an independent acquisition without its own claim. Even the exact
        # same holder's valid claim cannot satisfy this attempt's obligation.
        a = ledger.claim(X)
        temp_id, attempt_id = uuid4().hex, uuid4().hex
        b = replace(a, attempt_id=attempt_id, members=(replace(a.members[0], temp_id=temp_id),))
        with ledger.db.write_connection() as conn:
            for table in (attempts, manifest, acquisitions):
                row = dict(conn.execute(select(table)).mappings().one())
                row["attempt_id"] = attempt_id
                if table is acquisitions:
                    row["temp_id"] = temp_id
                conn.execute(table.insert().values(row))
        with pytest.raises(PayloadAttemptError):
            ledger.seal(b)
        with ledger.db.write_connection() as conn:
            abort_on(conn, ledger.binding, a, disposition_id="lost-other")
        with ledger.db.connection() as conn:
            assert conn.scalars(select(digests.c.protection_hint)).all() == [1]
            assert conn.scalars(select(claims.c.attempt_id)).all() == [a.attempt_id]
            assert conn.scalars(select(acquisitions.c.temp_id).where(acquisitions.c.attempt_id == b.attempt_id)).all() == [temp_id]
        with pytest.raises(PayloadAttemptError):
            ledger.seal(b)

    def test_member_retirement_is_exact_across_a_multi_member_seal(self, ledger: _Ledger) -> None:
        from sqlalchemy.exc import IntegrityError

        from elspeth.core.landscape.schema import payload_retirements_table as retirements
        from elspeth.core.payload_ledger.protection import ProtectionState, inspect_protection_on, refresh_hints_on

        sealed = ledger.seal(ledger.claim(X, Z))
        with ledger.db.write_connection() as conn:
            conn.execute(
                retirements.insert().values(
                    retirement_id="one",
                    namespace=ledger.binding.namespace,
                    kind="RUN",
                    holder_id="owner",
                    generation=1,
                    sha256=X,
                    incarnation=1,
                    critical=False,
                    decision_hash="1" * 64,
                    retired_at=read_landscape_decision_time(conn),
                    state="DUE",
                    revision=1,
                )
            )
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(claims.update().where(claims.c.sha256 == Z).values(retirement_id="one", protection_ended_by="one"))
            conn.execute(claims.update().where(claims.c.sha256 == X).values(retirement_id="one", protection_ended_by="one"))
            conn.execute(acquisitions.update().where(acquisitions.c.sha256 == X).values(protection_ended_by="one"))
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(claims.update().where(claims.c.sha256 == X).values(retirement_id=None))
            refresh_hints_on(conn, ledger.binding, (X, Z), operation_id="one", actor_id="who")
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.CLEAR
            assert inspect_protection_on(conn, ledger.binding, sha256=Z, incarnation=1) is ProtectionState.PROTECTED
            with pytest.raises(PayloadAttemptError):
                require_seal_on(conn, ledger.binding, sealed)
            # A second acquisition cannot inherit a disposition issued for
            # another attempt while it is still PENDING.
            new_id = uuid4().hex
            for table in (attempts, manifest, acquisitions, claims):
                query = select(table)
                if table is not attempts:
                    query = query.where(table.c.sha256 == X)
                row = dict(conn.execute(query).mappings().one())
                row["attempt_id"] = new_id
                if table is attempts:
                    row.update(state="PENDING", sealed_at=None, member_count=1)
                if table is acquisitions:
                    row.update(temp_id=uuid4().hex, protection_ended_by=None)
                if table is claims:
                    row.update(state="PENDING", protection_ended_by=None)
                conn.execute(table.insert().values(row))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.INCONSISTENT

    def test_exact_attempt_commit_readback(self, ledger: _Ledger) -> None:
        from elspeth.core.payload_ledger.attempts import matches_attempt_on

        pending = ledger.claim(X, Z)
        with ledger.db.connection() as conn:
            assert matches_attempt_on(conn, ledger.binding, pending)
            assert not matches_attempt_on(conn, ledger.binding, replace(pending, members=pending.members[:1]))
            assert not matches_attempt_on(
                conn, ledger.binding, replace(pending, authority=replace(pending.authority, reservation_id=uuid4().hex))
            )
        sealed = ledger.seal(pending)
        with ledger.db.connection() as conn:
            assert not matches_attempt_on(conn, ledger.binding, pending)
            assert matches_attempt_on(conn, ledger.binding, sealed)
            assert not matches_attempt_on(
                conn, ledger.binding, replace(sealed, members=(replace(sealed.members[0], byte_receipt="other"), sealed.members[1]))
            )

    @pytest.mark.parametrize("ended_claim", [False, True])
    def test_partial_disposition_is_detected_even_with_a_zero_hint(self, ledger: _Ledger, ended_claim: bool) -> None:
        from elspeth.core.payload_ledger.protection import ProtectionState, has_live_sources_on, inspect_protection_on

        pending = ledger.claim(X)
        with ledger.db.write_connection() as conn:
            now = read_landscape_decision_time(conn)
            conn.execute(attempts.update().values(state="INVALIDATED", disposition_id="stop", invalidated_at=now))
            if ended_claim:
                conn.execute(claims.update().values(protection_ended_by="stop"))
            conn.execute(digests.update().values(protection_hint=0))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.INCONSISTENT
            assert has_live_sources_on(conn, ledger.binding, (X,))
            if not ended_claim:
                conn.execute(claims.update().values(protection_ended_by="stop"))
            conn.execute(acquisitions.update().values(protection_ended_by="stop"))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.CLEAR
            assert not has_live_sources_on(conn, ledger.binding, (X,))
            assert conn.scalar(select(attempts.c.attempt_id)) == pending.attempt_id

    def test_undisposed_seal_cannot_be_discounted_by_attempt_state_alone(self, ledger: _Ledger) -> None:
        from elspeth.core.payload_ledger.protection import ProtectionState, inspect_protection_on

        ledger.seal(ledger.claim(X))
        with ledger.db.write_connection() as conn:
            conn.execute(attempts.update().values(state="RETIRED", disposition_id="unrelated"))
            conn.execute(digests.update().values(protection_hint=0))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.INCONSISTENT
            conn.execute(holders.update().values(state="RETIRED", retirement_id="other", retired_at=read_landscape_decision_time(conn)))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.INCONSISTENT

    def test_correctly_retired_unpublished_seal_no_longer_protects(self, ledger: _Ledger) -> None:
        from elspeth.core.payload_ledger.protection import ProtectionState, inspect_protection_on

        ledger.seal(ledger.claim(X))
        with ledger.db.write_connection() as conn:
            retire_staging_on(conn, ledger.binding, ledger.authority, retirement_id="done")
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.CLEAR

    def test_false_zero_and_false_positive_both_require_quarantine(self, ledger: _Ledger) -> None:
        from elspeth.core.payload_ledger.protection import ProtectionState, inspect_protection_on

        pending = ledger.claim(X)
        with ledger.db.write_connection() as conn:
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.PROTECTED
            conn.execute(digests.update().values(protection_hint=0))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.INCONSISTENT
            conn.execute(digests.update().values(protection_hint=1))
            abort_on(conn, ledger.binding, pending, disposition_id="abort")
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.CLEAR
            conn.execute(digests.update().values(protection_hint=1))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.INCONSISTENT
            conn.execute(digests.update().values(protection_hint=0))
            _quarantine(conn, ledger.binding, X)
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.QUARANTINED

    @pytest.mark.parametrize("seal", [True, False])
    def test_independent_acquisition_catches_missing_claim_pair(self, ledger: _Ledger, seal: bool) -> None:
        from elspeth.core.payload_ledger.protection import ProtectionState, inspect_protection_on

        pending = ledger.claim(X)
        if seal:
            ledger.seal(pending)
        with ledger.db.write_connection() as conn:
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.PROTECTED
            new_id = uuid4().hex
            for table in (attempts, manifest, acquisitions):
                row = dict(conn.execute(select(table)).mappings().one())
                row["attempt_id"] = new_id
                if table is acquisitions:
                    row["temp_id"] = uuid4().hex
                conn.execute(table.insert().values(row))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.INCONSISTENT

    def test_freeze_gates_claim_seal_and_publication_but_preserves_abort(self, ledger: _Ledger) -> None:
        from elspeth.contracts.payload_identity import PayloadLedgerError
        from elspeth.core.landscape.schema import payload_members_table, payload_work_table

        pending = ledger.claim(X)
        sealed = ledger.seal(ledger.claim(X))
        with ledger.db.write_connection() as conn:
            now = read_landscape_decision_time(conn)
            conn.execute(
                payload_work_table.insert().values(
                    work_id="test",
                    namespace=ledger.binding.namespace,
                    kind="PURGE",
                    seed_sha256=X,
                    seed_incarnation=1,
                    revision=1,
                    topology_revision=0,
                    state="FROZEN",
                    planner_id="owner",
                    created_at=now,
                    cutoff=now,
                    member_count=1,
                )
            )
            conn.execute(
                payload_members_table.insert().values(
                    work_id="test",
                    sha256=X,
                    namespace=ledger.binding.namespace,
                    incarnation=1,
                    discovery_ordinal=0,
                    state="FROZEN",
                )
            )
        with pytest.raises(PayloadLedgerError, match="frozen"):
            ledger.claim(X)
        with pytest.raises(PayloadLedgerError, match="frozen"):
            ledger.seal(pending)
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadLedgerError, match="frozen"):
                require_seal_on(conn, ledger.binding, sealed)
            abort_on(conn, ledger.binding, pending, disposition_id="abort")
            conn.execute(payload_members_table.update().values(state="RELEASED"))
        with ledger.db.write_connection() as conn:
            require_seal_on(conn, ledger.binding, sealed)
        ledger.claim(X)

    def test_current_digest_rechecked_against_pending_and_sealed_members(self, ledger: _Ledger) -> None:
        pending = ledger.claim(X)
        sealed = ledger.seal(ledger.claim(X))
        with ledger.db.write_connection() as conn:
            require_seal_on(conn, ledger.binding, sealed)
            # Plant the later incarnation directly. It has the same digest,
            # protective hint and receipt as the old one.
            conn.execute(_EPOCH.values(namespace=ledger.binding.namespace))
            conn.execute(digests.update().values(state="DELETING", purge_epoch="epoch"))
            conn.execute(digests.update().values(state="DELETED", byte_receipt=None, purge_epoch=None))
            conn.execute(digests.update().values(state="ACTIVE", incarnation=2))
            conn.execute(digests.update().values(byte_receipt="verified"))
        with pytest.raises(PayloadAttemptError):
            ledger.seal(pending)
        with ledger.db.write_connection() as conn, pytest.raises(PayloadAttemptError):
            require_seal_on(conn, ledger.binding, sealed)

    @pytest.mark.parametrize("seal_before_reap", [False, True], ids=["reap-first", "seal-first"])
    def test_abandoned_attempt_needs_its_committed_disposition_for_reaping(self, ledger: _Ledger, seal_before_reap: bool) -> None:
        abandoned = ledger.claim(X)
        with ledger.db.write_connection() as conn:
            other = reserve_holder_on(
                conn,
                ledger.binding,
                kind=PayloadHolderKind.SHARE,
                holder_id="owner",
                owner_id="worker",
                request_id="share",
                expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
            )
        survivor = replace(ledger, authority=other).claim(X)
        with pytest.raises(RuntimeError, match="interrupted"), ledger.db.write_connection() as conn:
            retire_staging_on(conn, ledger.binding, ledger.authority, retirement_id="lost")
            raise RuntimeError("interrupted")
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                reap_on(conn, ledger.binding, attempt_id=abandoned.attempt_id)
            assert conn.scalars(select(attempts.c.state)).all() == ["PENDING", "PENDING"]
            retire_staging_on(conn, ledger.binding, ledger.authority, retirement_id="abandoned")
        with pytest.raises(PayloadAuthorityError):
            ledger.seal(abandoned)
        if seal_before_reap:
            sealed = ledger.seal(survivor)
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadBindingError):
                reap_on(conn, replace(ledger.binding, store_id="changed"), attempt_id=abandoned.attempt_id)
            reap_on(conn, ledger.binding, attempt_id=abandoned.attempt_id)
        if not seal_before_reap:
            sealed = ledger.seal(survivor)
        with ledger.db.write_connection() as conn:
            require_seal_on(conn, ledger.binding, sealed)
            assert set(conn.execute(select(attempts.c.attempt_id, attempts.c.state, attempts.c.disposition_id))) == {
                (abandoned.attempt_id, "REAPED", "abandoned"),
                (survivor.attempt_id, "SEALED", None),
            }
            assert set(conn.execute(select(acquisitions.c.attempt_id, acquisitions.c.temp_id))) == {
                (abandoned.attempt_id, abandoned.members[0].temp_id),
                (survivor.attempt_id, survivor.members[0].temp_id),
            }
            assert conn.execute(select(digests.c.byte_receipt, digests.c.protection_hint)).one() == ("verified", 1)

    def test_rejects_stale_pending_and_publication_after_caller_rollback(self, ledger: _Ledger) -> None:
        pending = ledger.claim(X)
        with pytest.raises(RuntimeError, match="rollback"), ledger.db.write_connection() as conn:
            sealed = seal_on(
                conn, ledger.binding, pending, verified=(VerifiedMember.for_attempt(pending, pending.members[0], byte_receipt="verified"),)
            )
            raise RuntimeError("rollback")
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                require_seal_on(conn, ledger.binding, sealed)
            with pytest.raises(PayloadBindingError):
                abort_on(conn, replace(ledger.binding, store_id="wrong"), pending, disposition_id="cancel")
            assert conn.execute(select(attempts.c.state)).scalar_one() == "PENDING"
            abort_on(conn, ledger.binding, pending, disposition_id="cancel")
        with pytest.raises(PayloadAttemptError):
            ledger.seal(pending)
        with ledger.db.write_connection() as conn:
            assert conn.execute(select(digests.c.protection_hint, digests.c.byte_receipt)).one() == (0, None)
            with pytest.raises(PayloadAttemptError):
                abort_on(conn, ledger.binding, pending, disposition_id="rewrite")

    @pytest.mark.parametrize("omitted", ["claim", "manifest_hash"])
    def test_publication_requires_its_own_claim_and_manifest_hash(self, ledger: _Ledger, omitted: str) -> None:
        original = ledger.seal(ledger.claim(X))
        other_id = uuid4().hex
        other = replace(original, attempt_id=other_id, members=(replace(original.members[0], attempt_id=other_id),))
        with ledger.db.write_connection() as conn:
            # Plant an incomplete copy alongside an intact same-holder seal.
            for table in (attempts, manifest, acquisitions, claims):
                if table is claims and omitted == "claim":
                    continue
                row = dict(conn.execute(select(table)).mappings().one())
                row["attempt_id"] = other.attempt_id
                if table is acquisitions:
                    row["temp_id"] = uuid4().hex
                if table is attempts and omitted == "manifest_hash":
                    row["manifest_hash"] = "0" * 64
                conn.execute(table.insert().values(row))
            require_seal_on(conn, ledger.binding, original)
            with pytest.raises(PayloadAttemptError):
                require_seal_on(conn, ledger.binding, other)

    @pytest.mark.parametrize("older_incarnation", [False, True])
    @pytest.mark.parametrize("seal", [False, True])
    def test_revival_refuses_any_live_acquisition(self, ledger: _Ledger, older_incarnation: bool, seal: bool) -> None:
        pending = ledger.claim(X)
        if seal:
            ledger.seal(pending)
        with ledger.db.write_connection() as conn:
            # Plant contradictory history. The hint alone is no proof that
            # the independent pending or sealed acquisition was disposed.
            conn.execute(_EPOCH.values(namespace=ledger.binding.namespace))
            conn.execute(digests.update().values(state="DELETING", protection_hint=0, purge_epoch="epoch"))
            conn.execute(digests.update().values(state="DELETED", byte_receipt=None, purge_epoch=None))
            if older_incarnation:
                conn.execute(digests.update().values(state="ACTIVE", incarnation=2))
                conn.execute(digests.update().values(state="DELETING", purge_epoch="epoch"))
                conn.execute(digests.update().values(state="DELETED", purge_epoch=None))
        with pytest.raises(PayloadAttemptError, match="live acquisition"):
            ledger.claim(X)
        with ledger.db.connection() as conn:
            assert conn.execute(select(digests.c.state, digests.c.incarnation)).one() == ("DELETED", 2 if older_incarnation else 1)
            assert conn.execute(select(attempts.c.attempt_id)).scalar_one() == pending.attempt_id

    def test_retirement_uses_bounded_disposition_pages_and_one_timestamp(self, ledger: _Ledger) -> None:
        with ledger.db.write_connection() as conn:
            for _ in range(201):
                claim_on(conn, ledger.binding, ledger.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
        counts: list[int] = []
        with ledger.db.write_connection() as conn:

            @event.listens_for(conn, "after_execute")
            def observe(
                connection: Connection, statement: object, multiparams: object, params: object, options: object, result: object
            ) -> None:
                if isinstance(statement, Update) and statement.table is attempts:
                    assert isinstance(result, CursorResult)
                    counts.append(result.rowcount)

            retire_staging_on(conn, ledger.binding, ledger.authority, retirement_id="retire")
        assert sum(counts) == 201
        assert all(0 < count <= 100 for count in counts)
        with ledger.db.connection() as conn:
            clock = conn.execute(select(holders.c.retired_at)).scalar_one()
            assert conn.scalars(select(attempts.c.invalidated_at).distinct()).all() == [clock]
            assert conn.scalars(select(attempts.c.state).distinct()).all() == ["INVALIDATED"]
            assert conn.execute(select(digests.c.protection_hint)).scalar_one() == 0

    def test_authority_decision_time_is_used_for_the_corresponding_write(self, ledger: _Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
        samples: list[datetime] = []

        def observe(conn: Connection) -> datetime:
            now = read_landscape_decision_time(conn)
            samples.append(now)
            return now

        monkeypatch.setattr(authority_module, "read_landscape_decision_time", observe)
        first = ledger.claim(X)
        sealed = ledger.seal(first)
        other = ledger.claim(Z)
        with ledger.db.write_connection() as conn:
            abort_on(conn, ledger.binding, other, disposition_id="abort")
            required_at = require_seal_on(conn, ledger.binding, sealed)
        admitted, sealed_at, admitted_other, aborted, authorized_at = samples
        assert required_at == authorized_at
        with ledger.db.connection() as conn:
            assert (
                conn.scalar(select(attempts.c.attempt_id).where(attempts.c.admitted_at == admitted, attempts.c.sealed_at == sealed_at))
                == first.attempt_id
            )
            assert (
                conn.scalar(
                    select(attempts.c.attempt_id).where(attempts.c.admitted_at == admitted_other, attempts.c.invalidated_at == aborted)
                )
                == other.attempt_id
            )


def _exit_after_claim(url: str, binding: PayloadBinding, authority: PayloadAuthority, attempt_id: str) -> None:
    with LandscapeDB.from_url(url, create_tables=False) as db:
        with db.write_connection() as conn:
            claim_on(conn, binding, authority, attempt_id=attempt_id, members=(ClaimRequest(X, True),))
        os._exit(73)


@dataclass
class _SQLiteWork:
    steps: int = 0


@contextmanager
def _sqlite_work(conn: Connection) -> Iterator[_SQLiteWork]:
    """Count executed VM instructions separately from statement preparation."""
    raw = conn.connection.driver_connection
    assert isinstance(raw, sqlite3.Connection)
    executing = False
    work = _SQLiteWork()

    def preparing(*args: object) -> None:
        nonlocal executing
        executing = False

    def started(query: str) -> None:
        nonlocal executing
        executing = True

    def tick() -> int:
        if executing:
            work.steps += 1
        return 0

    # SQLite can also call the progress handler while compiling SQL, which
    # varies with statement cache reuse. Trace starts after preparation.
    event.listen(conn, "before_cursor_execute", preparing)
    raw.set_trace_callback(started)
    raw.set_progress_handler(tick, 1)
    try:
        yield work
    finally:
        raw.set_progress_handler(None, 0)
        raw.set_trace_callback(None)
        event.remove(conn, "before_cursor_execute", preparing)


class TestSQLiteAttempts(AttemptCases):
    """Run the same cases against a file-backed SQLite database."""

    def test_lost_receipt_is_damage_and_not_a_missing_registration(self, ledger: _Ledger) -> None:
        """Bytes that were verified once are registered. Losing their receipt contradicts the ledger."""
        with pytest.raises(PayloadUnregisteredError) as absent:
            ledger.claim(X, supplied=False)
        assert absent.value.digests == {X}
        ledger.seal(ledger.claim(X))
        with ledger.db.write_connection() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_digests_update")
            conn.execute(digests.update().values(byte_receipt=None))
        with pytest.raises(PayloadAttemptError, match="requires a current receipt") as damaged:
            ledger.claim(X, supplied=False)
        assert type(damaged.value) is PayloadAttemptError

    def test_digest_that_cleanup_removes_has_no_registration_to_adopt(self, ledger: _Ledger) -> None:
        row = {"namespace": ledger.binding.namespace, "incarnation": 3, "protection_hint": 0}
        with ledger.db.write_connection() as conn:
            conn.execute(_EPOCH.values(namespace=ledger.binding.namespace))
            conn.execute(digests.insert().values(sha256=X, state="DELETED", **row))
            conn.execute(digests.insert().values(sha256=Z, state="DELETING", byte_receipt="verified", purge_epoch="epoch", **row))
        for sha256 in (X, Z):
            with pytest.raises(PayloadUnregisteredError) as absent:
                ledger.claim(sha256, supplied=False)
            assert absent.value.digests == {sha256}

    @pytest.mark.parametrize("operation", ["readback", "publication", "seal", "freeze"])
    def test_one_attempt_work_is_bounded_as_the_run_accumulates_claims(self, ledger: _Ledger, operation: str) -> None:
        """Use SQLite VM steps to distinguish one member lookup from a scan of unrelated claims or past closures."""
        from elspeth.core.landscape.schema import payload_members_table, payload_work_table
        from elspeth.core.payload_ledger.protection import require_unfrozen_on

        if operation == "seal":
            # Equal-cost indexes can be created in either order. Exercise
            # the order where a digest-only lookup walks every attempt.
            with ledger.db.write_connection() as conn:
                (current,) = (idx for idx in claims.indexes if idx.name == "ix_payload_claim_current")
                current.drop(conn)
                current.create(conn)
        sealed = ledger.seal(ledger.claim(X))

        def measure(conn: Connection) -> int:
            if operation == "seal":
                pending = claim_on(
                    conn, ledger.binding, ledger.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True), ClaimRequest(Z, True))
                )
            with _sqlite_work(conn) as work:
                if operation == "publication":
                    require_seal_on(conn, ledger.binding, sealed)
                elif operation == "readback":
                    assert matches_attempt_on(conn, ledger.binding, sealed)
                elif operation == "seal":
                    verified = tuple(VerifiedMember.for_attempt(pending, m, byte_receipt="verified") for m in pending.members)
                    seal_on(conn, ledger.binding, pending, verified=verified)
                else:
                    require_unfrozen_on(conn, ledger.binding, ((X, 1),))
            return work.steps

        with ledger.db.write_connection() as conn:
            small = measure(conn)
            if operation == "seal":
                for _ in range(512):
                    claim_on(conn, ledger.binding, ledger.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
            elif operation == "freeze":
                keys = [f"{i:064x}" for i in range(256)]
                now = read_landscape_decision_time(conn)
                conn.execute(
                    payload_work_table.insert().values(
                        namespace=ledger.binding.namespace,
                        kind="PURGE",
                        seed_incarnation=1,
                        revision=1,
                        topology_revision=0,
                        state="WITHDRAWN",
                        planner_id="owner",
                        created_at=now,
                        cutoff=now,
                        completed_at=now,
                        member_count=1,
                    ),
                    [{"work_id": key, "seed_sha256": key} for key in keys],
                )
                conn.execute(
                    payload_members_table.insert().values(
                        namespace=ledger.binding.namespace,
                        incarnation=1,
                        discovery_ordinal=0,
                        state="RELEASED",
                    ),
                    [{"work_id": key, "sha256": key} for key in keys],
                )
            else:
                keys = [f"{i:064x}" for i in range(256)]
                claim_on(
                    conn, ledger.binding, ledger.authority, attempt_id=uuid4().hex, members=tuple(ClaimRequest(key, True) for key in keys)
                )
            large = measure(conn)
        assert small > 0 and 0 < large < 2 * small, (small, large)

    @pytest.mark.timing_sensitive
    def test_process_loss_after_committed_claim(self, ledger: _Ledger, tmp_path: Path) -> None:
        survivor = ledger.claim(X)
        attempt_id = uuid4().hex
        process = multiprocessing.get_context("spawn").Process(
            target=_exit_after_claim,
            args=(f"sqlite:///{tmp_path / 'landscape.db'}", ledger.binding, ledger.authority, attempt_id),
        )
        process.start()
        process.join(timeout=30)
        assert process.exitcode == 73

        # The writer vanished before returning any handle. Recover only its
        # exact acquisition from the database, including the committed temp ID.
        with ledger.db.write_connection() as conn:
            with pytest.raises(PayloadAttemptError):
                reap_on(conn, ledger.binding, attempt_id=attempt_id)
            row = conn.execute(select(acquisitions).where(acquisitions.c.attempt_id == attempt_id)).one()
            assert row.temp_id is not None and row.temp_id != survivor.members[0].temp_id
            abandoned = PendingAttempt(
                ledger.authority,
                attempt_id,
                (AcquiredMember(row.sha256, row.incarnation, row.byte_receipt, row.temp_id, quarantine_ids=()),),
            )
            abort_on(conn, ledger.binding, abandoned, disposition_id="worker-abort")
        with ledger.db.write_connection() as conn:
            reap_on(conn, ledger.binding, attempt_id=attempt_id)
            assert conn.scalar(select(digests.c.protection_hint)) == 1
        sealed = ledger.seal(survivor)
        with ledger.db.write_connection() as conn:
            require_seal_on(conn, ledger.binding, sealed)
            assert set(conn.execute(select(attempts.c.attempt_id, attempts.c.state))) == {
                (attempt_id, "REAPED"),
                (survivor.attempt_id, "SEALED"),
            }


def test_member_values_require_exact_scalars() -> None:
    with pytest.raises(PayloadAttemptError):
        ClaimRequest("A" * 64, True)
    with pytest.raises(PayloadAttemptError):
        ClaimRequest(X, cast(bool, 1))
    with pytest.raises(PayloadAttemptError):
        VerifiedMember(X, True, "receipt", attempt_id=uuid4().hex, quarantine_ids=())
    for receipt in ("", "a" * 65, "\x00", "\ud800"):
        with pytest.raises(PayloadAttemptError):
            VerifiedMember(X, 1, receipt, attempt_id=uuid4().hex, quarantine_ids=())
