"""Retained purge reservations and permits in caller-owned transactions."""

from __future__ import annotations

import errno
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.payload_admission import ClaimRequest
from elspeth.contracts.payload_identity import PayloadAuthority, PayloadBinding, PayloadHolderKind, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadPermitState, PayloadReservationOrigin
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_epochs_table as epochs
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_retirements_table as due
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger import effects, issuance
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.protection import PayloadProtectionError
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.unit.core.payload_ledger.test_arbitration import purge

X = "1" * 64
Y = "2" * 64


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


@pytest.fixture
def suppressed_writes(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_permit BEFORE INSERT ON payload_permits WHEN NEW.issuance_id = 'omitted' BEGIN SELECT RAISE(IGNORE); END"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_terminal BEFORE UPDATE ON payload_members WHEN NEW.terminal_id = 'omitted' BEGIN SELECT RAISE(IGNORE); END"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_transfer BEFORE UPDATE ON payload_reservations "
            "WHEN NEW.epoch_id = 'omitted' BEGIN SELECT RAISE(IGNORE); END"
        )


def _plan(
    conn: Connection,
    binding: PayloadBinding,
    key: issuance.PurgeMember,
    *,
    kind: str = "RECONCILE",
    sibling: str | None = None,
) -> None:
    now = read_landscape_decision_time(conn)
    conn.execute(
        work.insert().values(
            namespace=binding.namespace,
            work_id=key.work_id,
            kind=kind,
            seed_sha256=key.sha256,
            seed_incarnation=key.incarnation,
            revision=1,
            topology_revision=0,
            state="APPROVED",
            planner_id="planner",
            created_at=now,
            cutoff=now,
            member_count=2 if sibling is not None else 1,
            verified_count=2 if sibling is not None else 1,
        )
    )
    seed = members.insert().values(
        namespace=binding.namespace,
        work_id=key.work_id,
        sha256=key.sha256,
        incarnation=key.incarnation,
        discovery_ordinal=0,
        state="VERIFIED",
    )
    conn.execute(seed)
    if sibling is not None:
        conn.execute(seed.values(sha256=sibling, discovery_ordinal=1, parent_sha256=key.sha256))


def _open(db: LandscapeDB, binding: PayloadBinding, epoch_id: str = "first") -> issuance.PurgeEpoch:
    with db.write_connection() as conn:
        return issuance.open_epoch_on(conn, binding, epoch_id=epoch_id, executor_id=f"executor-{epoch_id}", storage="local")


def reserve_for_test(
    db: LandscapeDB,
    binding: PayloadBinding,
    epoch: issuance.PurgeEpoch,
    *,
    sha256: str,
    work_id: str = "work",
    incarnation: int = 1,
    receipt: str | None = None,
    origin: PayloadReservationOrigin = PayloadReservationOrigin.ACTIVE,
) -> issuance.Reservation:
    """Seed a singleton nomination and use the production reservation path."""
    key = issuance.PurgeMember(work_id, sha256, incarnation)
    with db.write_connection() as conn:
        if origin is not PayloadReservationOrigin.ABSENT:
            conn.execute(
                digests.insert().values(
                    namespace=binding.namespace,
                    sha256=sha256,
                    state=origin.value,
                    incarnation=incarnation,
                    byte_receipt=receipt,
                    protection_hint=0,
                )
            )
        _plan(conn, binding, key)
    with db.write_connection() as conn:
        reservation = issuance.reserve_on(conn, binding, epoch, key, planner_id="planner", revision=1)
        assert conn.execute(work.update().where(work.c.work_id == work_id).values(state="ADMITTED")).rowcount == 1
    with db.read_only_connection() as conn:
        assert issuance.confirm_reservation_on(conn, reservation)
    return reservation


def _prior_reservation(db: LandscapeDB, binding: PayloadBinding, epoch: issuance.PurgeEpoch, *, sha256: str = Y) -> issuance.Reservation:
    """Resume a committed admission independently of the planner and protection recount."""
    member = issuance.PurgeMember("previous", sha256, 5)
    with db.write_connection() as conn:
        _plan(conn, binding, member)
        conn.execute(
            digests.insert().values(
                namespace=binding.namespace,
                sha256=sha256,
                incarnation=5,
                byte_receipt="previous-bytes",
                protection_hint=1,
                state="DELETING",
                purge_epoch=epoch.epoch_id,
            )
        )
        conn.execute(
            reservations.insert().values(
                namespace=binding.namespace,
                sha256=sha256,
                incarnation=5,
                work_id=member.work_id,
                original_receipt="previous-bytes",
                original_hint=1,
                state="HELD",
                origin="ACTIVE",
                epoch_id=epoch.epoch_id,
                reserved_at=read_landscape_decision_time(conn),
            )
        )
        conn.execute(members.update().where(members.c.work_id == member.work_id).values(state="RESERVED"))
        conn.execute(work.update().where(work.c.work_id == member.work_id).values(state="ADMITTED"))
    return issuance.Reservation(epoch, member, PayloadReservationOrigin.ACTIVE, "previous-bytes", 1)


def _quarantine(conn: Connection, binding: PayloadBinding, sha256: str) -> None:
    conn.execute(
        events.insert().values(
            event_id="hold",
            namespace=binding.namespace,
            sha256=sha256,
            event_kind="DISCREPANCY",
            operation_id="inspection",
            actor_id="checker",
            recorded_at=read_landscape_decision_time(conn),
            evidence_json="{}",
        )
    )
    conn.execute(quarantine.insert().values(original_event_id="hold", namespace=binding.namespace, sha256=sha256))


def _assert_decision(
    conn: Connection,
    reservation: issuance.Reservation,
    operation_id: str,
    action: str,
    details: dict[str, int | str | None],
) -> None:
    """Pin the exact stored representation, including absent versus null evidence."""
    expected = {
        "action": action,
        "work_id": reservation.member.work_id,
        "incarnation": reservation.member.incarnation,
        "epoch_id": reservation.epoch.epoch_id,
        "storage": reservation.epoch.storage,
        "origin": reservation.origin.value,
        "original_receipt": reservation.original_receipt,
        "original_hint": reservation.original_hint,
        **details,
    }
    value = conn.execute(
        select(events.c.evidence_json).where(
            events.c.operation_id == operation_id,
            events.c.actor_id == reservation.epoch.executor_id,
            events.c.sha256 == reservation.member.sha256,
            events.c.event_kind == "DECISION",
        )
    ).scalar_one()
    assert value.encode() == json.dumps(expected, sort_keys=True).encode()


def _outcome(
    owner: effects.PayloadIssuer,
    permit: issuance.Issuance,
    state: PayloadPermitState,
    *,
    removed_bytes: int | None = 31,
) -> effects.DefinitiveOutcome:
    """Supply only the dispatcher result. Keep owner checks, SQL and transactions real."""
    removed = state is PayloadPermitState.REMOVED
    outcome = effects.DefinitiveOutcome(
        permit,
        state,
        effects.StorageProfile(owner.epoch.storage),
        int(removed),
        removed_bytes if removed else 0,
        None if removed else errno.EACCES if state is PayloadPermitState.FAILED else errno.ENOENT,
        owner,
    )
    owner._sent = True
    owner._outcome = outcome
    return outcome


def _approved_purge(db: LandscapeDB, binding: PayloadBinding, *, group: bool) -> issuance.PurgeMember:
    from tests.unit.core.payload_ledger.test_closure import _retired_stage

    seed = issuance.PurgeMember("purge", X, 1)
    with db.write_connection() as conn:
        _retired_stage(conn, binding, *((X, Y) if group else (X,)))
        _plan(conn, binding, seed, kind="PURGE", sibling=Y if group else None)
        assert conn.execute(due.update().where(due.c.sha256 == X).values(work_id=seed.work_id, revision=2)).rowcount == 1
    return seed


def _holder(db: LandscapeDB, binding: PayloadBinding) -> PayloadAuthority:
    with db.write_connection() as conn:
        return reserve_holder_on(
            conn,
            binding,
            kind=PayloadHolderKind.RUN,
            holder_id="owner",
            owner_id="worker",
            request_id="request",
            expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
        )


def _local_identity(*, start_ticks: int = 895, pid_namespace: int = 402692) -> str:
    return effects.local_executor_id(
        machine_id="a" * 32,
        boot_id="b" * 32,
        pid_namespace=pid_namespace,
        pid=3333,
        start_ticks=start_ticks,
        nonce="c" * 32,
    )


def _death(epoch: issuance.PurgeEpoch, *, start_ticks: int = 895, pid_namespace: int = 402692) -> issuance.VerifiedExecutorExit:
    return issuance.VerifiedExecutorExit(
        epoch,
        "host-verifier",
        "exit",
        machine_id="a" * 32,
        boot_id="b" * 32,
        pid_namespace=pid_namespace,
        pid=3333,
        start_ticks=start_ticks,
        nonce="c" * 32,
    )


class IssuanceCases:
    def test_exact_epoch_confirmation_and_rollback(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.engine.connect() as conn, pytest.raises(PayloadBindingError):
            issuance.open_epoch_on(conn, binding, epoch_id="epoch", executor_id="issuer", storage="local")
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadBindingError):
                issuance.open_epoch_on(conn, replace(binding, store_id="other"), epoch_id="epoch", executor_id="issuer", storage="local")
            epoch = issuance.open_epoch_on(conn, binding, epoch_id="epoch", executor_id="issuer", storage="local")
            assert not issuance.confirm_epoch_on(conn, epoch)
            conn.rollback()
        with ledger_db.read_only_connection() as conn:
            assert not issuance.confirm_epoch_on(conn, epoch)
            assert conn.execute(select(epochs)).first() is None
        with ledger_db.write_connection() as conn:
            epoch = issuance.open_epoch_on(conn, binding, epoch_id="epoch", executor_id="issuer", storage="local")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_epoch_on(conn, epoch)
            assert not issuance.confirm_epoch_on(conn, replace(epoch, executor_id="other"))
            assert not issuance.confirm_epoch_on(conn, replace(epoch, epoch_id="other"))
            assert not issuance.confirm_epoch_on(conn, replace(epoch, storage="shared"))
            assert not issuance.confirm_epoch_on(conn, replace(epoch, binding=replace(binding, store_id="other")))
            assert not issuance.confirm_close_on(conn, epoch, close_id="uncommitted")
        with ledger_db.write_connection() as conn, pytest.raises(issuance.PayloadIssuanceError):
            issuance.open_epoch_on(conn, binding, epoch_id="second", executor_id="issuer", storage="local")

    @pytest.mark.parametrize("origin", list(PayloadReservationOrigin))
    def test_exact_origin_and_transfer(self, ledger_db: LandscapeDB, tmp_path: Path, origin: PayloadReservationOrigin) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        epoch, successor = _open(ledger_db, binding), _open(ledger_db, binding, "second")
        receipt = "verified" if origin is PayloadReservationOrigin.ACTIVE else None
        incarnation = 1 if origin is PayloadReservationOrigin.ABSENT else 7
        old = reserve_for_test(ledger_db, binding, epoch, sha256=X, receipt=receipt, incarnation=incarnation, origin=origin)
        assert old == issuance.Reservation(epoch, issuance.PurgeMember("work", X, incarnation), origin, receipt, 0)
        with ledger_db.write_connection() as conn:
            current = issuance.transfer_on(conn, binding, old, successor)
        assert current == replace(old, epoch=successor)
        with ledger_db.read_only_connection() as conn:
            assert not issuance.confirm_reservation_on(conn, old)
            assert issuance.confirm_reservation_on(conn, current)
            _assert_decision(conn, old, "work", "reserve", {"revision": 1, "planner_id": "planner"})
            _assert_decision(conn, current, "work", "transfer", {"previous_epoch": "first", "resolved_issuance": None})
            assert conn.execute(select(digests)).one() == (binding.namespace, X, "DELETING", incarnation, receipt, 0, "second")
            row = conn.execute(select(reservations)).one()
            assert (row.origin, row.original_hint, row.original_receipt, row.epoch_id) == (origin, 0, receipt, "second")
        with ledger_db.write_connection() as conn:
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.issue_on(conn, binding, old, issuance_id="late")
            permit = issuance.issue_on(conn, binding, current, issuance_id="send")
            assert not issuance.confirm_issuance_on(conn, permit)
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_issuance_on(conn, permit)
            assert not issuance.confirm_issuance_on(conn, replace(permit, issuance_id="late"))
            assert not issuance.confirm_issuance_on(conn, replace(permit, reservation=old))
            _assert_decision(conn, current, "send", "issue", {})
        with ledger_db.write_connection() as conn:
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.transfer_on(conn, binding, current, epoch)
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.issue_on(conn, binding, current, issuance_id="second")
            assert conn.execute(select(permits.c.issuance_id, permits.c.state)).one() == ("send", "ISSUING")

    @pytest.mark.parametrize("origin", list(PayloadReservationOrigin))
    def test_close_restores_exact_unissued_origin(self, ledger_db: LandscapeDB, tmp_path: Path, origin: PayloadReservationOrigin) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        receipt = "verified" if origin is PayloadReservationOrigin.ACTIVE else None
        incarnation = 1 if origin is PayloadReservationOrigin.ABSENT else 7
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="first")
            held = reserve_for_test(ledger_db, binding, owner.epoch, sha256=X, receipt=receipt, incarnation=incarnation, origin=origin)
            joined = owner.join()
            with scope.transaction() as conn:
                with pytest.raises(PayloadLedgerError):
                    issuance.close_epoch_on(conn, binding, replace(joined), close_id="forged")
                issuance.close_epoch_on(conn, binding, joined, close_id="yield")
                assert not issuance.confirm_close_on(conn, owner.epoch, close_id="yield")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_close_on(conn, owner.epoch, close_id="yield")
            assert not issuance.confirm_close_on(conn, owner.epoch, close_id="late")
            assert not issuance.confirm_epoch_on(conn, owner.epoch)
            _assert_decision(conn, held, "yield", "return", {})
            # Nothing was removed, so only a digest that was deleted before says so.
            expected = "DELETED" if origin is PayloadReservationOrigin.DELETED else "ACTIVE"
            assert conn.execute(select(digests)).one() == (binding.namespace, X, expected, incarnation, receipt, 0, None)
            assert conn.scalar(select(reservations.c.state)) == "RETURNED"
            assert conn.scalar(select(members.c.state)) == "RELEASED"
            assert conn.scalar(select(work.c.state)) == "WITHDRAWN"

    def test_certified_unsent_preserves_issuance(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="first")
            reservation = _prior_reservation(ledger_db, binding, owner.epoch)
            permit = owner.issue(reservation, issuance_id="request")
            joined = owner.join()
            unsent = owner.certify_unsent(permit)
            with scope.transaction() as conn:
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.close_epoch_on(conn, binding, joined, close_id="premature")
                with pytest.raises(PayloadLedgerError):
                    issuance.certify_unsent_on(conn, binding, replace(unsent), disposition_id="forged")
                issuance.certify_unsent_on(conn, binding, unsent, disposition_id="stopped")
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.issue_on(conn, binding, reservation, issuance_id="reuse")
            with scope.transaction() as conn:
                issuance.close_epoch_on(conn, binding, joined, close_id="yield")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.UNSENT, disposition_id="stopped")
            _assert_decision(conn, reservation, "stopped", "UNSENT", {"issuance_id": "request"})
            assert conn.execute(select(permits.c.proof_json)).scalar_one() is None
            assert not issuance.confirm_issuance_on(conn, permit)
            assert conn.execute(select(digests)).one() == (binding.namespace, Y, "DELETING", 5, "previous-bytes", 1, "first")
            assert conn.scalar(select(reservations.c.state)) == "HELD"

    @pytest.mark.parametrize(
        ("state", "removed_bytes"),
        [
            (PayloadPermitState.REMOVED, 31),
            (PayloadPermitState.REMOVED, None),
            (PayloadPermitState.ABSENT, 0),
            (PayloadPermitState.LOGICAL, 0),
        ],
    )
    def test_terminal_after_quarantine(
        self, ledger_db: LandscapeDB, tmp_path: Path, state: PayloadPermitState, removed_bytes: int | None
    ) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        storage = effects.StorageProfile.SHARED if state is PayloadPermitState.LOGICAL else effects.StorageProfile.LOCAL
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=storage, epoch_id="first")
            reservation = _prior_reservation(ledger_db, binding, owner.epoch)
            permit = owner.issue(reservation, issuance_id="request")
            outcome = _outcome(owner, permit, state, removed_bytes=removed_bytes)
            with scope.transaction() as conn:
                _quarantine(conn, binding, Y)
            with ledger_db.read_only_connection() as conn:
                assert issuance.confirm_pending_on(conn, permit)
                assert not issuance.confirm_issuance_on(conn, permit)
            with scope.transaction() as conn:
                with pytest.raises(PayloadLedgerError):
                    issuance.settle_on(conn, binding, replace(outcome), disposition_id="forged")
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.settle_on(conn, binding, outcome, disposition_id="")
                issuance.settle_on(conn, binding, outcome, disposition_id="decision")
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.settle_on(conn, binding, outcome, disposition_id="duplicate")
                assert not issuance.confirm_disposition_on(conn, permit, state=state, disposition_id="decision")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_disposition_on(conn, permit, state=state, disposition_id="decision")
            assert not issuance.confirm_disposition_on(conn, permit, state=state, disposition_id="other")
            assert not issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.UNSENT, disposition_id="decision")
            assert conn.execute(select(digests)).one() == (binding.namespace, Y, "DELETED", 5, None, 0, None)
            assert conn.execute(select(members.c.state, members.c.terminal_id)).one() == ("SETTLED", "decision")
            assert conn.execute(select(reservations.c.state, reservations.c.disposition_id)).one() == ("SETTLED", "decision")
            _assert_decision(
                conn,
                reservation,
                "decision",
                state.value,
                {
                    "issuance_id": "request",
                    "physical_removals": int(state is PayloadPermitState.REMOVED),
                    "removed_bytes": removed_bytes,
                    "errno": None if state is PayloadPermitState.REMOVED else errno.ENOENT,
                },
            )
            assert conn.execute(select(permits.c.proof_json)).scalar_one() is None
            if state is PayloadPermitState.LOGICAL:
                from elspeth.core.landscape.schema import payload_reconciliation_table as nominations

                row = conn.execute(select(nominations)).one()
                assert (row.issuance_id, row.namespace, row.sha256, row.incarnation, row.reconciled_at) == (
                    "request",
                    binding.namespace,
                    Y,
                    5,
                    None,
                )

    def test_failure_retry_is_atomic(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="first")
            reservation = _prior_reservation(ledger_db, binding, owner.epoch)
            permit = owner.issue(reservation, issuance_id="request")
            failure = _outcome(owner, permit, PayloadPermitState.FAILED)
            with scope.transaction() as conn:
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.retry_on(conn, binding, failure, disposition_id="atomic", issuance_id="request")
                assert conn.scalar(select(permits.c.state)) == "ISSUING"
                assert conn.scalar(select(events.c.event_id).where(events.c.operation_id == "atomic")) is None
            retry = owner.retry(failure, disposition_id="first-error", issuance_id="replacement")
            with ledger_db.read_only_connection() as conn:
                assert issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.FAILED, disposition_id="first-error")
                assert issuance.confirm_issuance_on(conn, retry)
            second = _outcome(owner, retry, PayloadPermitState.FAILED)
            with scope.transaction() as conn:
                issuance.settle_on(conn, binding, second, disposition_id="second-error")
            joined = owner.join()
            with scope.transaction() as conn:
                issuance.close_epoch_on(conn, binding, joined, close_id="yield")
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(permits.c.state)).scalars().all() == ["FAILED", "FAILED"]
            for operation, request in (("first-error", "request"), ("second-error", "replacement")):
                _assert_decision(
                    conn,
                    reservation,
                    operation,
                    "FAILED",
                    {"issuance_id": request, "physical_removals": 0, "removed_bytes": 0, "errno": errno.EACCES},
                )
            assert conn.execute(select(permits.c.proof_json)).scalars().all() == [None, None]
            assert conn.scalar(select(digests.c.state)) == "DELETING"
            assert conn.scalar(select(members.c.state)) == "RESERVED"

    def test_d17_exact_recovery_and_retained_history(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn:
            first = issuance.open_epoch_on(conn, binding, epoch_id="first", executor_id=_local_identity(), storage="local")
        original = reserve_for_test(ledger_db, binding, first, sha256=Y, work_id="previous", incarnation=5, receipt="previous-bytes")
        with ledger_db.write_connection() as conn:
            permit = issuance.issue_on(conn, binding, original, issuance_id="lost")
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="second")
            with scope.transaction() as conn:
                assert issuance.held_reservations_on(conn, binding, work_id="previous", limit=1) == (original,)
                assert issuance.held_reservations_on(conn, binding, work_id="previous", limit=1, after_sha256=Y) == ()
                assert issuance.pending_issuance_on(conn, binding, original) == permit
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.transfer_on(conn, binding, original, owner.epoch)
                with pytest.raises(issuance.PayloadIssuanceError):
                    _death(first, start_ticks=896)
                with pytest.raises(issuance.PayloadIssuanceError):
                    _death(first, pid_namespace=402693)
                death = _death(first)
                drain = issuance.VerifiedRequestDrain(permit, "storage-verifier", "exit", "drain")
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.D17Proof(_death(replace(first, epoch_id="second")), drain, "proof")
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.D17Proof(death, replace(drain, exit_receipt_id="wrong"), "proof")
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.D17Proof(death, replace(drain, receipt_id="exit"), "proof")
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.D17Proof(death, replace(drain, receipt_id=""), "proof")
                for other in (replace(permit, issuance_id="unknown"), replace(permit, reservation=replace(original, original_hint=1))):
                    mismatch = issuance.D17Proof(death, replace(drain, issuance=other), "proof")
                    with pytest.raises(issuance.PayloadIssuanceError):
                        issuance.transfer_on(conn, binding, original, owner.epoch, proof=mismatch)
                assert conn.scalar(select(permits.c.state)) == "ISSUING"
                proof = issuance.D17Proof(death, drain, "proof")
                recovered = issuance.transfer_on(conn, binding, original, owner.epoch, proof=proof)
                assert issuance.pending_issuance_on(conn, binding, recovered) is None
            with ledger_db.read_only_connection() as conn:
                assert issuance.confirm_transfer_on(conn, recovered, proof=proof)
                assert not issuance.confirm_transfer_on(conn, recovered, proof=replace(proof, drain=replace(drain, receipt_id="other")))
                assert issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.RESOLVED, disposition_id="proof")
                assert issuance.confirm_reservation_on(conn, recovered)
                assert not issuance.confirm_issuance_on(conn, permit)
                _assert_decision(conn, original, "proof", "RESOLVED", {"issuance_id": "lost", "successor_epoch": "second"})
                _assert_decision(conn, recovered, "previous", "transfer", {"previous_epoch": "first", "resolved_issuance": "lost"})
                stored = conn.execute(select(permits.c.proof_json)).scalar_one()
                expected = {
                    "storage": "local",
                    "executor_id": _local_identity(),
                    "epoch_id": "first",
                    "issuance_id": "lost",
                    "successor_epoch": "second",
                    "successor_executor": owner.epoch.executor_id,
                    "exit_verifier_id": "host-verifier",
                    "exit_receipt_id": "exit",
                    "drain_verifier_id": "storage-verifier",
                    "drain_receipt_id": "drain",
                }
                assert stored.encode() == json.dumps(expected, sort_keys=True).encode()
                proof_record = json.loads(stored)
                assert (proof_record["issuance_id"], proof_record["executor_id"]) == ("lost", _local_identity())
                assert {"machine_id", "boot_id", "pid", "start_ticks", "pid_namespace", "nonce"}.isdisjoint(proof_record)
                assert (proof_record["exit_receipt_id"], proof_record["drain_receipt_id"]) == ("exit", "drain")
            joined = owner.join()
            with scope.transaction() as conn:
                issuance.close_epoch_on(conn, binding, joined, close_id="yield")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_close_on(conn, owner.epoch, close_id="yield")
            assert conn.execute(select(digests)).one() == (binding.namespace, Y, "DELETING", 5, "previous-bytes", 0, "second")
            assert conn.execute(select(reservations.c.state, reservations.c.epoch_id)).one() == ("HELD", "second")
        holder = _holder(ledger_db, binding)
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadProtectionError):
                claim_on(conn, binding, holder, attempt_id="a" * 32, members=(ClaimRequest(Y, False),))
            assert conn.execute(select(claims)).first() is None
        third = _open(ledger_db, binding, "third")
        with ledger_db.write_connection() as conn:
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.issue_on(conn, binding, recovered, issuance_id="late")
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.transfer_on(conn, binding, recovered, third, proof=proof)
            fresh = issuance.transfer_on(conn, binding, recovered, third)
        with ledger_db.write_connection() as conn:
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.issue_on(conn, binding, fresh, issuance_id="lost")
            successor = issuance.issue_on(conn, binding, fresh, issuance_id="repeat")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_issuance_on(conn, successor)
            assert issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.RESOLVED, disposition_id="proof")

    def test_local_evidence_cannot_resolve_a_shared_request(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn:
            first = issuance.open_epoch_on(conn, binding, epoch_id="first", executor_id="host", storage="shared")
            second = issuance.open_epoch_on(conn, binding, epoch_id="second", executor_id="other", storage="shared")
        held = _prior_reservation(ledger_db, binding, first)
        with ledger_db.write_connection() as conn:
            permit = issuance.issue_on(conn, binding, held, issuance_id="pending")
        with ledger_db.write_connection() as conn:
            with pytest.raises(issuance.PayloadIssuanceError):
                death = _death(first)
                drain = issuance.VerifiedRequestDrain(permit, "storage-verifier", "exit", "drain")
                issuance.transfer_on(conn, binding, held, second, proof=issuance.D17Proof(death, drain, "proof"))
            assert conn.scalar(select(permits.c.state)) == "ISSUING"
            assert conn.scalar(select(digests.c.purge_epoch)) == "first"

    def test_never_issued_transfer_keeps_hint_at_clean_close(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        previous = _prior_reservation(ledger_db, binding, _open(ledger_db, binding))
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="second")
            with scope.transaction() as conn:
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.transfer_on(conn, binding, replace(previous, original_hint=0), owner.epoch)
                current = issuance.transfer_on(conn, binding, previous, owner.epoch)
                assert current == replace(previous, epoch=owner.epoch)
            joined = owner.join()
            with scope.transaction() as conn:
                issuance.close_epoch_on(conn, binding, joined, close_id="return")
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(digests)).one() == (binding.namespace, Y, "ACTIVE", 5, "previous-bytes", 1, None)
            assert conn.scalar(select(reservations.c.state)) == "RETURNED"

    def test_recounts_before_first_reservation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        epoch = _open(ledger_db, binding)
        holder = _holder(ledger_db, binding)
        key = issuance.PurgeMember("work", X, 1)
        with ledger_db.write_connection() as conn:
            claim_on(conn, binding, holder, attempt_id="a" * 32, members=(ClaimRequest(X, True),))
            _plan(conn, binding, key)
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadProtectionError, match="protection recount"):
                issuance.reserve_on(conn, binding, epoch, key, planner_id="planner", revision=1)
            assert conn.scalar(select(digests.c.state)) == "ACTIVE"
            assert conn.scalar(select(members.c.state)) == "VERIFIED"
            assert conn.execute(select(reservations)).first() is None

    def test_singleton_close_requeues_only_the_assigned_seed(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        key = _approved_purge(ledger_db, binding, group=False)
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="purge")
            with scope.transaction() as conn:
                for planner, revision in (("stale", 1), ("planner", 2)):
                    with pytest.raises(issuance.PayloadIssuanceError):
                        issuance.reserve_on(conn, binding, owner.epoch, key, planner_id=planner, revision=revision)
                issuance.reserve_on(conn, binding, owner.epoch, key, planner_id="planner", revision=1)
                conn.execute(work.update().values(state="ADMITTED"))
            joined = owner.join()
            with scope.transaction() as conn:
                issuance.close_epoch_on(conn, binding, joined, close_id="yield")
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(due.c.state, due.c.work_id, due.c.revision)).one() == ("DUE", None, 3)
            assert conn.execute(select(digests.c.state, digests.c.byte_receipt)).one() == ("ACTIVE", "receipt")
            assert conn.scalar(select(work.c.state)) == "WITHDRAWN"
        holder = _holder(ledger_db, binding)
        with ledger_db.write_connection() as conn:
            claim_on(conn, binding, holder, attempt_id="a" * 32, members=(ClaimRequest(X, False),))
            fresh = replace(key, work_id="later")
            _plan(conn, binding, fresh, kind="PURGE")
            assert conn.execute(due.update().where(due.c.sha256 == X).values(work_id=fresh.work_id, revision=4)).rowcount == 1
        later = _open(ledger_db, binding, "later")
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadProtectionError, match="protection recount"):
                issuance.reserve_on(conn, binding, later, fresh, planner_id="planner", revision=1)
            assert conn.scalar(select(digests.c.state)) == "ACTIVE"

    def test_group_admission_quarantine_and_independent_transfer(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        seed = _approved_purge(ledger_db, binding, group=True)
        sibling = replace(seed, sha256=Y)
        successor = _open(ledger_db, binding, "successor")
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="issuer")
            with scope.transaction() as conn:
                first = issuance.reserve_on(conn, binding, owner.epoch, seed, planner_id="planner", revision=1)
            with scope.transaction() as conn:
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.issue_on(conn, binding, first, issuance_id="premature")
                second = issuance.reserve_on(conn, binding, owner.epoch, sibling, planner_id="planner", revision=1)
                conn.execute(work.update().values(state="ADMITTED"))
            with scope.transaction() as conn:
                assert issuance.held_reservations_on(conn, binding, work_id="purge", limit=1) == (first,)
                assert issuance.held_reservations_on(conn, binding, work_id="purge", limit=1, after_sha256=X) == (second,)
            permit = owner.issue(first, issuance_id="first-request")
            with scope.transaction() as conn:
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.issue_on(conn, binding, second, issuance_id="concurrent")
                moved = issuance.transfer_on(conn, binding, second, successor)
            with scope.transaction() as conn:
                _quarantine(conn, binding, X)
            with scope.transaction() as conn:
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.issue_on(conn, binding, moved, issuance_id="quarantined")
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.transfer_on(conn, binding, moved, owner.epoch)
                issuance.settle_on(conn, binding, _outcome(owner, permit, PayloadPermitState.REMOVED), disposition_id="removed")
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(digests.c.sha256, digests.c.state).order_by(digests.c.sha256)).all() == [
                (X, "DELETED"),
                (Y, "DELETING"),
            ]
            assert issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.REMOVED, disposition_id="removed")

    def test_close_leaves_never_issued_group_in_place(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        seed = _approved_purge(ledger_db, binding, group=True)
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="issuer")
            with scope.transaction() as conn:
                for member in (seed, replace(seed, sha256=Y)):
                    issuance.reserve_on(conn, binding, owner.epoch, member, planner_id="planner", revision=1)
                conn.execute(work.update().values(state="ADMITTED"))
            joined = owner.join()
            with scope.transaction() as conn:
                issuance.close_epoch_on(conn, binding, joined, close_id="yield")
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(digests.c.state)).scalars().all() == ["DELETING", "DELETING"]
            assert conn.execute(select(members.c.state)).scalars().all() == ["RESERVED", "RESERVED"]
            assert conn.scalar(select(work.c.state)) == "ADMITTED"
            assert issuance.confirm_close_on(conn, owner.epoch, close_id="yield")

    @pytest.mark.usefixtures("suppressed_writes")
    def test_suppressed_permit_and_member_roll_back(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with purge(ledger_db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="first")
            held = _prior_reservation(ledger_db, binding, owner.epoch)
            with scope.transaction() as conn:
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.issue_on(conn, binding, held, issuance_id="omitted")
                assert conn.execute(select(permits)).first() is None
            permit = owner.issue(held, issuance_id="request")
            outcome = _outcome(owner, permit, PayloadPermitState.REMOVED)
            with scope.transaction() as conn:
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.settle_on(conn, binding, outcome, disposition_id="omitted")
                assert conn.scalar(select(permits.c.state)) == "ISSUING"
                assert conn.scalar(select(digests.c.state)) == "DELETING"
                assert conn.scalar(select(reservations.c.state)) == "HELD"
                assert conn.scalar(select(members.c.state)) == "RESERVED"
                assert conn.scalar(select(events.c.event_id).where(events.c.operation_id == "omitted")) is None
            with scope.transaction() as conn:
                issuance.settle_on(conn, binding, outcome, disposition_id="recorded")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.REMOVED, disposition_id="recorded")

    @pytest.mark.usefixtures("suppressed_writes")
    def test_uncommitted_transfer_never_retires_permit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn:
            first = issuance.open_epoch_on(conn, binding, epoch_id="first", executor_id=_local_identity(), storage="local")
        held = _prior_reservation(ledger_db, binding, first)
        successor = _open(ledger_db, binding, "omitted")
        with ledger_db.write_connection() as conn:
            permit = issuance.issue_on(conn, binding, held, issuance_id="pending")
        with ledger_db.write_connection() as conn:
            drain = issuance.VerifiedRequestDrain(permit, "storage-verifier", "exit", "drain")
            proof = issuance.D17Proof(_death(first), drain, "disposition")
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.transfer_on(conn, binding, held, successor, proof=proof)
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_issuance_on(conn, permit)
            assert conn.execute(select(permits.c.state, permits.c.proof_json)).one() == ("ISSUING", None)
            assert conn.scalar(select(digests.c.purge_epoch)) == "first"
            assert conn.scalar(select(reservations.c.epoch_id)) == "first"
            assert conn.scalar(select(events.c.event_id).where(events.c.operation_id == "disposition")) is None

    def test_stale_identity_and_wrong_storage_do_not_issue(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        first = _open(ledger_db, binding)
        held = _prior_reservation(ledger_db, binding, first)
        with ledger_db.write_connection() as conn:
            shared = issuance.open_epoch_on(conn, binding, epoch_id="other", executor_id="shared", storage="shared")
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.transfer_on(conn, binding, held, shared)
            for epoch in (replace(first, storage="shared"), replace(first, executor_id="other"), shared):
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.issue_on(conn, binding, replace(held, epoch=epoch), issuance_id="unbound")
            for member in (replace(held.member, incarnation=4), replace(held.member, work_id="other")):
                with pytest.raises(issuance.PayloadIssuanceError):
                    issuance.issue_on(conn, binding, replace(held, member=member), issuance_id="unbound")
            permit = issuance.issue_on(conn, binding, held, issuance_id="request")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_issuance_on(conn, permit)
            assert not issuance.confirm_issuance_on(conn, replace(permit, issued_at=permit.issued_at + timedelta(microseconds=1)))


class TestSQLiteIssuance(IssuanceCases):
    """Run on a disposable on-disk SQLite database."""
