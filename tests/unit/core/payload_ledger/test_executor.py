"""Bounded private purges use only provisioned, disposable test directories."""

from __future__ import annotations

import errno
import fcntl
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic
from types import ModuleType
from unittest.mock import DEFAULT, patch

import pytest
from sqlalchemy import Connection, event, select

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts import RunStatus, payload_policy
from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.enums import NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_epochs_table as epochs
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, closure, effects, executor, issuance, semantics
from elspeth.core.payload_ledger.arbitration import PayloadContentionError
from elspeth.core.payload_ledger.binding import PayloadBindingError, PayloadIdentityCorruptError
from elspeth.core.payload_ledger.discovery import PurgeCursor
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_transaction
from elspeth.core.payload_ledger.grants import ShareGrants
from elspeth.core.payload_ledger.liveness import AdvisoryFallback, LockMode, NestedAcquisitionError, liveness_lock
from elspeth.core.payload_ledger.protection import PayloadProtectionError, quarantine_on
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root
from elspeth.core.payload_ledger.retirement import PayloadRetirementContradiction, retire_on, retirement_page_on
from elspeth.core.retention.purge import _POLICY
from tests.fixtures.landscape import make_factory, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.payload_ledger.test_arbitration import limits, one_clock, purge
from tests.unit.core.payload_ledger.test_closure import _drive, _start
from tests.unit.core.payload_ledger.test_effects import _local
from tests.unit.core.payload_ledger.test_grants import _issue
from tests.unit.core.payload_ledger.test_issuance import _death, _local_identity
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_retirement import _finish
from tests.unit.core.payload_ledger.test_runtime import promoted, staged


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _retired(db: LandscapeDB, tmp_path: Path, *content: bytes) -> tuple[PayloadBinding, tuple[str, ...]]:
    context = staged(db, tmp_path)
    refs = tuple(context.store.store(item) for item in content)
    binding = context.store.binding
    context.retire_staging()
    return binding, refs


def _approved(db: LandscapeDB, binding: PayloadBinding, key: str) -> closure.ClosurePlan:
    with db.write_connection() as conn:
        (candidate,) = retirement_page_on(conn, binding, cutoff=read_landscape_decision_time(conn))
        retire_on(conn, binding, candidate, retirement_id="due", actor_id="test")
    return _drive(db, binding, _start(db, binding, key))


def _approval(db: LandscapeDB, binding: PayloadBinding) -> executor.PurgeQualification:
    # The test explicitly qualifies this disposable fixture alone.
    return executor.PurgeQualification(
        db=db, binding=binding, storage=effects.StorageProfile.LOCAL, mount=effects.observe_mount(binding), activation_id="fixture"
    )


def _policy() -> executor.PurgePolicy:
    return executor.PurgePolicy(
        arbitration=limits(), page_size=10, max_pages=80, batch_seconds=20, disposition_seconds=10, disposition_attempts=3
    )


def _cutoff(db: LandscapeDB) -> datetime:
    with db.connection() as conn:
        return read_landscape_decision_time(conn)


def _execute(
    db: LandscapeDB,
    binding: PayloadBinding,
    *,
    cutoff: datetime | None = None,
    policy: executor.PurgePolicy | None = None,
    stop: Event | None = None,
    cursor: PurgeCursor | None = None,
) -> executor.PurgeProgress:
    return executor.execute_purge_batch(
        db,
        binding,
        cutoff=_cutoff(db) if cutoff is None else cutoff,
        actor_id="operator",
        qualification=_approval(db, binding),
        policy=_policy() if policy is None else policy,
        stop=stop,
        cursor=cursor,
    )


def _file(binding: PayloadBinding, digest: str) -> Path:
    return binding.root / digest[:2] / digest


def _orphan(binding: PayloadBinding, data: bytes) -> str:
    key = sha256(data).hexdigest()
    path = _file(binding, key)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(data)
    return key


def _reconcile(
    db: LandscapeDB,
    binding: PayloadBinding,
    candidates: tuple[str, ...],
    *,
    policy: executor.PurgePolicy | None = None,
    cursor: PurgeCursor | None = None,
) -> executor.PurgeProgress:
    return executor.execute_reconcile_batch(
        db,
        binding,
        cutoff=_cutoff(db),
        actor_id="operator",
        qualification=_approval(db, binding),
        policy=_policy() if policy is None else policy,
        candidates=candidates,
        cursor=cursor,
    )


def _pass(db: LandscapeDB, binding: PayloadBinding, *, cutoff: datetime, max_batches: int = 10, page_size: int = 1) -> executor.PurgePass:
    return executor.execute_purge_pass(
        db,
        binding,
        actor_id="operator",
        cutoff=cutoff,
        qualification=_approval(db, binding),
        max_batches=max_batches,
        policy=replace(_policy(), page_size=page_size),
    )


def _outstanding(db: LandscapeDB, tmp_path: Path, *, reconcile: bool = False) -> tuple[executor.PurgeQualification, issuance.Issuance]:
    """Leave an unresolved permit with a deterministic identity for synthetic attestations."""
    if reconcile:
        binding = provision_payload_root(db, tmp_path / "payload")
        keys = (_orphan(binding, b"original"),)
    else:
        binding, keys = _retired(db, tmp_path, b"original")
    with (
        patch.object(effects, "_current_local_executor", return_value=_local_identity()),
        patch.object(os, "unlink", side_effect=OSError(errno.EIO, "uncertain")),
    ):
        first = _reconcile(db, binding, keys) if reconcile else _execute(db, binding)
    (pending,) = first.unresolved
    assert pending.reservation.epoch.executor_id == _local_identity()
    return _approval(db, binding), pending


def _attestation(pending: issuance.Issuance) -> issuance.D17Proof:
    return issuance.D17Proof(
        _death(pending.reservation.epoch), issuance.VerifiedRequestDrain(pending, "storage", "exit", "drain"), "resolved"
    )


@contextmanager
def _supervised(
    approval: executor.PurgeQualification, verify: Callable[[issuance.Issuance], issuance.D17Proof | None]
) -> Iterator[executor.PurgeQualification]:
    assert approval.supervisor is None
    from elspeth.core.payload_ledger.supervision import LocalSupervisor

    with (
        LocalSupervisor(binding=approval.binding, activation_id=approval.activation_id, mount=approval.mount) as supervisor,
        patch.object(LocalSupervisor, "proof_for", side_effect=verify),
    ):
        yield replace(approval, supervisor=supervisor)


def _recover(qualification: executor.PurgeQualification, *, reconcile: bool = False, stop: Event | None = None) -> executor.PurgeProgress:
    db, binding = qualification.db, qualification.binding
    if reconcile:
        return executor.execute_reconcile_batch(
            db,
            binding,
            candidates=(),
            cutoff=_cutoff(db),
            actor_id="operator",
            qualification=qualification,
            policy=_policy(),
            stop=stop,
        )
    return executor.execute_purge_batch(
        db,
        binding,
        cutoff=_cutoff(db),
        actor_id="operator",
        qualification=qualification,
        policy=_policy(),
        stop=stop,
    )


def _connected(db: LandscapeDB, tmp_path: Path, *, outputs: int = 2) -> tuple[PayloadBinding, tuple[str, ...], datetime]:
    """All source outputs depend on the same classification input."""
    store = active_run_payload(db, tmp_path / "payload", "run")
    token = store.authority.token
    assert token is not None
    factory = make_factory(db, payload_store=store)
    register_test_node(factory.data_flow, store.run_id, "source", node_type=NodeType.SOURCE, plugin_name="loader")
    source = {"source_plugin": "loader"}
    refs = [stable_hash(source)]
    for count in range(2, 2 * outputs + 1, 2):
        output = {"count": count}
        op = factory.execution.begin_operation("source", "source_load", coordination_token=token, input_data=source)
        factory.execution.complete_operation(op.operation_id, "completed", coordination_token=token, output_data=output, duration_ms=1)
        refs.append(stable_hash(output))
    cutoff = _finish(_Writer(db, store.binding, store.authority))
    return store.binding, tuple(sorted(refs)), cutoff


@contextmanager
def _killed(target: type | ModuleType, name: str) -> Iterator[None]:
    """End the process at this call. Nothing is joined, certified or closed afterwards."""
    with (
        patch.object(target, name, autospec=True, side_effect=KeyboardInterrupt),
        patch.object(executor._Batch, "_finish_after_yield", autospec=True),
        pytest.raises(KeyboardInterrupt),
    ):
        yield


@pytest.mark.parametrize("primary_kind", [OSError, AuditIntegrityError, KeyboardInterrupt])
@pytest.mark.parametrize("cleanup_kind", [RuntimeError, AuditIntegrityError])
def test_purge_preserves_failure_identity_and_reports_failed_cleanup(
    ledger_db: LandscapeDB, tmp_path: Path, primary_kind: type[BaseException], cleanup_kind: type[Exception]
) -> None:
    binding, _ = _retired(ledger_db, tmp_path, b"content")
    primary = primary_kind("operation")
    cleanup = cleanup_kind("cleanup")
    integrity_first = primary_kind is OSError and cleanup_kind is AuditIntegrityError
    expected, linked = (cleanup, primary) if integrity_first else (primary, cleanup)
    with (
        patch.object(executor._Batch, "run", autospec=True, side_effect=primary),
        patch.object(executor._Batch, "_finish_after_yield", autospec=True, side_effect=cleanup),
        pytest.raises(type(expected)) as raised,
    ):
        _execute(ledger_db, binding)
    assert raised.value is expected
    assert raised.value.__cause__ is linked
    if expected is primary:
        assert f"Purge disposition needs verification after {cleanup_kind.__name__}" in primary.__notes__


class ExecutorCases:
    def test_closure_confirmation_preserves_corrupt_registration(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"content")
        plan = _approved(ledger_db, binding, key)
        corruption = PayloadIdentityCorruptError("Unexpected namespace epoch")
        with (
            patch.object(closure, "require_ready_registration_on", autospec=True, side_effect=corruption),
            pytest.raises(PayloadCommitUnknown) as raised,
            durable_transaction(ledger_db, confirm=lambda conn: closure.matches_closure_on(conn, binding, plan)),
        ):
            pass
        assert raised.value.__cause__ is corruption

    def test_confirm_exact_closure_page_before_issue(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"content")
        plan = _approved(ledger_db, binding, key)
        with purge(ledger_db, binding) as scope:
            issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
            with durable_transaction(
                ledger_db, transaction=scope.transaction, confirm=lambda c: closure.matches_closure_on(c, binding, updated)
            ) as conn:
                updated, page = closure.admit_page_on(conn, binding, plan, epoch=issuer.epoch, limit=1)
                assert not closure.matches_closure_on(conn, binding, updated)
            (reservation,) = page
            assert reservation.epoch == issuer.epoch
            assert reservation.member == issuance.PurgeMember(plan.work_id, key, 1)
            with ledger_db.read_only_connection() as conn:
                assert issuance.confirm_reservation_on(conn, reservation)
                assert not closure.matches_closure_on(conn, binding, plan)
                assert not closure.matches_closure_on(conn, binding, replace(updated, planner_id="other"))
                assert not closure.matches_closure_on(conn, replace(binding, root_id="wrong"), updated)

    @pytest.mark.parametrize("send", [False, True])
    def test_joined_exact_request_recovery(self, ledger_db: LandscapeDB, tmp_path: Path, send: bool) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"content")
        plan = _approved(ledger_db, binding, key)
        with purge(ledger_db, binding) as scope:
            issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
            with scope.transaction() as conn:
                closure.admit_closure_on(conn, binding, plan, epoch=issuer.epoch)
                (reservation,) = issuance.held_reservations_on(conn, binding, work_id=plan.work_id, limit=1)
            permit = issuer.issue(reservation, issuance_id="request")
            outcome = issuer.dispatch(permit) if send else None
            joined = issuer.join()
            request = joined.request("request")
            assert request is not None and request.issuance is permit
            assert request.sent is send and request.outcome is outcome
            assert joined.request("unrelated") is None

    def test_no_qualification_no_retirement(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"content")
        approved = _approval(ledger_db, binding)
        for approval in (
            None,
            replace(approved, storage=effects.StorageProfile.SHARED),
            replace(approved, mount=replace(approved.mount, root_inode=0)),
            replace(approved, binding=replace(binding, root_id="other")),
            replace(approved, activation_id=""),
        ):
            with pytest.raises(PayloadBindingError):
                executor.execute_purge_batch(
                    ledger_db, binding, cutoff=_cutoff(ledger_db), actor_id="operator", policy=_policy(), qualification=approval
                )
        with ledger_db.connection() as conn:
            assert conn.scalar(select(retirements.c.retirement_id)) is None
            assert conn.scalar(select(epochs.c.epoch_id)) is None
        assert _file(binding, digest).read_bytes() == b"content"

    @pytest.mark.parametrize("absent", [False, True])
    def test_approved_staging_settlement(self, ledger_db: LandscapeDB, tmp_path: Path, absent: bool) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"content")
        if absent:
            _file(binding, digest).unlink()
        result = _execute(ledger_db, binding)
        assert result.closed and result.epoch is not None
        assert result.complete and result.exit_code == 0 and not result.pending_members
        assert result.absent == int(absent) and not result.logical_completions
        assert result.physical_removals == (0 if absent else 1)
        assert result.removed_bytes == (0 if absent else 7)
        assert len(result.retirements) == 1
        assert not _file(binding, digest).exists()
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(permits.c.state)) == ("ABSENT" if absent else "REMOVED")
            assert conn.scalar(select(digests.c.state)) == "DELETED"
            assert conn.scalar(select(work.c.state)) == "COMPLETE"
            assert issuance.confirm_close_on(conn, result.epoch, close_id=result.close_id)
        again = _execute(ledger_db, binding)
        assert again.epoch is None
        assert not again.retirements and not again.dispositions

    def test_unknown_reservation_confirmation_never_issues(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"unknown")
        with patch.object(issuance, "confirm_reservation_on", return_value=False), pytest.raises(PayloadCommitUnknown):
            _execute(ledger_db, binding)
        assert _file(binding, digest).read_bytes() == b"unknown"
        with ledger_db.connection() as conn:
            assert conn.scalar(select(epochs.c.state)) == "CLOSED"
            assert conn.scalar(select(permits.c.state)) is None
            assert conn.scalar(select(digests.c.state)) == "ACTIVE"
        assert _execute(ledger_db, binding).physical_removals == 1

    @pytest.mark.parametrize("status", [RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.INTERRUPTED])
    def test_only_terminal_eligible_run_is_marked_before_dispatch(self, ledger_db: LandscapeDB, tmp_path: Path, status: RunStatus) -> None:
        context = staged(ledger_db, tmp_path)
        digest = context.store.store(b"payload")
        store = context.activate(token=promoted(context))
        binding = store.binding
        cutoff = _finish(_Writer(ledger_db, binding, store.authority), status=status)
        real_unlink = os.unlink
        observed: list[str] = []

        def checked_unlink(path: str, *, dir_fd: int) -> None:
            require_no_active_transaction(ledger_db.engine)
            assert path == digest
            with ledger_db.read_only_connection() as conn:
                row = conn.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one()
                assert row.payloads_purged_at is not None and row.reproducibility_grade == Grade.ATTRIBUTABLE_ONLY
                assert conn.scalar(select(permits.c.state)) == "ISSUING"
                assert conn.scalar(select(work.c.state)) == "ADMITTED"
                assert conn.scalar(select(digests.c.state)) == "DELETING"
            observed.append(path)
            real_unlink(path, dir_fd=dir_fd)

        with patch.object(os, "unlink", side_effect=checked_unlink):
            result = _execute(ledger_db, binding, cutoff=cutoff)
        if status is RunStatus.INTERRUPTED:
            assert not observed and result.epoch is None
            with ledger_db.connection() as conn:
                assert conn.scalar(select(runs.c.payloads_purged_at)) is None
        else:
            assert observed == [digest]
            assert result.physical_removals == 1

    def test_unbound_header_stops_all_work(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from tests.unit.core.payload_ledger.test_admission import _header

        binding, (digest,) = _retired(ledger_db, tmp_path, b"content")
        with ledger_db.write_connection() as conn:
            _header(conn, None, run_id="unbound", permit=None)
        with pytest.raises(PayloadLedgerError):
            _execute(ledger_db, binding)
        with ledger_db.connection() as conn:
            assert conn.scalar(select(retirements.c.retirement_id)) is None
        assert _file(binding, digest).exists()

    def test_slow_coverage_does_not_consume_the_first_work_window(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"delayed coverage")
        check = semantics.require_complete_on
        clock = executor.monotonic
        delay = 0.0

        def elapsed() -> float:
            return clock() + delay

        def slow(conn: Connection, target: PayloadBinding) -> None:
            nonlocal delay
            check(conn, target)
            delay += _policy().batch_seconds + 1

        with (
            patch.object(semantics, "require_complete_on", slow),
            patch.object(executor, "monotonic", elapsed),
            patch.object(arbitration, "monotonic", elapsed),
            patch.object(payload_policy, "monotonic", elapsed),
        ):
            result = _execute(ledger_db, binding)
        assert delay > _policy().batch_seconds
        assert not result.stopped and result.physical_removals == 1
        assert not _file(binding, digest).exists()

    def test_one_closed_read_snapshot_per_purge_or_reconciliation_call(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, _ = _retired(ledger_db, tmp_path, b"first", b"second")
        check = semantics.require_complete_on
        acquire = arbitration.arbitrate
        snapshots: list[Connection] = []

        def observed(conn: Connection, target: PayloadBinding) -> None:
            check(conn, target)
            snapshots.append(conn)
            if conn.dialect.name == "sqlite":
                assert conn.exec_driver_sql("PRAGMA query_only").scalar_one() == 1
            else:
                assert conn.get_isolation_level() == "REPEATABLE READ"
                assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"

        with patch.object(semantics, "require_complete_on", observed), patch.object(arbitration, "arbitrate", wraps=acquire) as lock:

            def verify_closed(*args: object, **kwargs: object) -> object:
                assert snapshots and snapshots[-1].closed
                return DEFAULT

            lock.side_effect = verify_closed
            result = _pass(ledger_db, binding, cutoff=_cutoff(ledger_db))
            assert result.complete and result.physical_removals == 2 and len(result.batches) >= 2
            assert len(snapshots) == 1
            _execute(ledger_db, binding)
            assert len(snapshots) == 2
            _reconcile(ledger_db, binding, ())
            assert len(snapshots) == 3

    @pytest.mark.parametrize("already_stopped", [False, True])
    def test_stopped_preflight_never_takes_the_window(self, ledger_db: LandscapeDB, tmp_path: Path, already_stopped: bool) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"keep")
        stop = Event()
        if already_stopped:
            stop.set()

        def cancel(conn: Connection, target: PayloadBinding) -> None:
            stop.set()

        with (
            patch.object(semantics, "require_complete_on", side_effect=cancel) as check,
            patch.object(arbitration, "arbitrate", wraps=arbitration.arbitrate) as lock,
        ):
            progress = _execute(ledger_db, binding, stop=stop)
            assert progress.stopped and progress.more and not progress.retirements
            assert check.call_count == (0 if already_stopped else 1)
            lock.assert_not_called()
        assert _file(binding, digest).exists()

    def test_nested_purge_refuses_before_snapshot_checkout(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, _ = _retired(ledger_db, tmp_path, b"nested")
        cutoff = _cutoff(ledger_db)

        def unexpected(*args: object) -> None:
            pytest.fail("checked out an additional connection inside arbitration")

        with liveness_lock(binding, LockMode.SHARED, budget_seconds=0):
            event.listen(ledger_db.engine, "checkout", unexpected)
            try:
                with pytest.raises(NestedAcquisitionError):
                    _execute(ledger_db, binding, cutoff=cutoff)
            finally:
                event.remove(ledger_db.engine, "checkout", unexpected)

    @pytest.mark.parametrize("point", ["confirmed", "unknown", "acknowledged", "syscall"])
    def test_interrupted_request_disposition(self, ledger_db: LandscapeDB, tmp_path: Path, point: str) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"once only")
        interrupt = KeyboardInterrupt()
        original_issue = effects.PayloadIssuer.issue
        original_dispatch = effects.PayloadIssuer.dispatch

        def issued(owner: effects.PayloadIssuer, reservation: issuance.Reservation, *, issuance_id: str) -> issuance.Issuance:
            original_issue(owner, reservation, issuance_id=issuance_id)
            raise interrupt

        def sent(owner: effects.PayloadIssuer, permit: issuance.Issuance) -> effects.DefinitiveOutcome:
            original_dispatch(owner, permit)
            raise interrupt

        if point == "confirmed":
            fail = patch.object(effects.PayloadIssuer, "issue", issued)
        elif point == "unknown":
            fail = patch.object(issuance, "confirm_issuance_on", side_effect=interrupt)
        elif point == "acknowledged":
            fail = patch.object(effects.PayloadIssuer, "dispatch", sent)
        else:
            fail = patch.object(os, "unlink", side_effect=interrupt)
        with fail, pytest.raises(KeyboardInterrupt) as raised:
            _execute(ledger_db, binding)
        assert raised.value is interrupt
        state = {"confirmed": "UNSENT", "unknown": "UNSENT", "acknowledged": "REMOVED", "syscall": "ISSUING"}
        with ledger_db.connection() as conn:
            assert conn.scalar(select(permits.c.state)) == state[point]
            assert conn.scalar(select(epochs.c.state)) == ("OPEN" if point == "syscall" else "CLOSED")
            assert conn.scalar(select(digests.c.state)) == ("DELETED" if point == "acknowledged" else "DELETING")
        assert _file(binding, key).exists() is (point != "acknowledged")

    def test_definitive_failure_new_epoch_and_once_only_success(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"retry")
        with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "blocked")) as unlink:
            first = _execute(ledger_db, binding)
        assert first.closed and first.physical_removals == 0 and first.dispositions[0].state == "FAILED"
        assert not first.complete and first.exit_code != 0
        assert first.pending_members == (first.dispositions[0].issuance.reservation.member,)
        assert unlink.call_count == 1
        assert _file(binding, digest).exists()
        second = _execute(ledger_db, binding)
        assert second.closed and second.epoch != first.epoch and second.physical_removals == 1
        with ledger_db.connection() as conn:
            assert set(conn.scalars(select(permits.c.state))) == {"FAILED", "REMOVED"}
            assert conn.scalar(select(work.c.state)) == "COMPLETE"

    def test_uncertain_unlink_blocks_takeover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"unknown")
        with patch.object(os, "unlink", side_effect=OSError(errno.EIO, "uncertain")) as unlink:
            first = _execute(ledger_db, binding)
            second = _execute(ledger_db, binding)
        assert unlink.call_count == 1
        assert not first.closed and first.unresolved == second.unresolved
        assert not second.complete and second.exit_code != 0 and not second.more
        assert second.pending_members == (first.unresolved[0].reservation.member,)
        assert first.unresolved[0].reservation.member.sha256 == digest
        assert first.physical_removals == second.physical_removals == 0
        with ledger_db.connection() as conn:
            assert conn.execute(select(permits.c.state)).all() == [("ISSUING",)]
            assert conn.scalar(select(digests.c.state)) == "DELETING"

    def test_uncertain_send_identity_survives_unavailable_cleanup(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"unknown")
        with (
            patch.object(os, "unlink", side_effect=OSError(errno.EIO, "uncertain")) as unlink,
            patch.object(arbitration, "arbitrate", side_effect=[purge(ledger_db, binding), PayloadContentionError("blocked")]) as scope,
        ):
            result = _execute(ledger_db, binding, policy=replace(_policy(), disposition_attempts=1))
        assert unlink.call_count == 1
        assert result.close is executor.CloseState.UNRESOLVED and result.more
        (unresolved,) = result.unresolved
        assert unresolved.reservation.member.sha256 == digest
        assert scope.call_count == 1
        with ledger_db.connection() as conn:
            assert issuance.confirm_pending_on(conn, unresolved)

    def test_held_terminal_seat_defers_retirement(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path)
        digest = stage.store.store(b"still in use")
        store = stage.activate(token=promoted(stage))
        cutoff = _finish(_Writer(ledger_db, store.binding, store.authority))
        coordinator = RunCoordinationRepository(ledger_db.engine)
        seat = coordinator.acquire_export_leadership(
            run_id=store.run_id, worker_id=mint_worker_id(store.run_id), window_seconds=60, payload_binding=store.binding
        )
        try:
            result = _execute(ledger_db, store.binding, cutoff=cutoff)
            (deferred,) = result.deferred
            assert deferred.sha256 == digest and not result.retirements and result.epoch is None
            assert _file(store.binding, digest).exists()
            with ledger_db.connection() as conn:
                assert conn.scalar(select(runs.c.payloads_purged_at)) is None
        finally:
            coordinator.release_seat(token=seat)
        assert _execute(ledger_db, store.binding, cutoff=cutoff).physical_removals == 1

    def test_settlement_budget_exhausted_retains_exact_request(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"sent")
        policy = replace(_policy(), disposition_attempts=1)
        with patch.object(issuance, "settle_on", side_effect=PayloadContentionError("blocked")):
            progress = _execute(ledger_db, binding, policy=policy)
        assert not _file(binding, digest).exists()
        assert progress.close is executor.CloseState.UNRESOLVED and progress.contention
        assert not progress.dispositions
        (request,) = progress.unresolved
        assert request.reservation.member.sha256 == digest
        with ledger_db.connection() as conn:
            assert issuance.confirm_pending_on(conn, request)
            assert conn.scalar(select(epochs.c.state)) == "OPEN"
        with patch.object(os, "unlink") as unlink:
            again = _execute(ledger_db, binding)
        unlink.assert_not_called()
        assert again.unresolved == (request,)

    @pytest.mark.parametrize("fail", ["busy", "exhausted", "lost", "unconfirmed"])
    def test_close_budget_and_exact_readback(self, ledger_db: LandscapeDB, tmp_path: Path, fail: str) -> None:
        binding, _ = _retired(ledger_db, tmp_path, b"answer")
        actual_close = issuance.close_epoch_on
        actual_confirm = issuance.confirm_close_on
        attempts: list[str] = []
        readbacks: list[str] = []

        def close(conn: Connection, target: PayloadBinding, joined: effects.JoinedIssuer, *, close_id: str) -> None:
            attempts.append(close_id)
            if fail == "exhausted" or (fail == "busy" and len(attempts) == 1):
                raise PayloadContentionError("busy")
            actual_close(conn, target, joined, close_id=close_id)

        def confirm(conn: Connection, epoch: issuance.PurgeEpoch, *, close_id: str) -> bool:
            readbacks.append(close_id)
            if fail == "unconfirmed" or (fail == "lost" and len(readbacks) == 1):
                return False
            return actual_confirm(conn, epoch, close_id=close_id)

        with patch.object(issuance, "close_epoch_on", close), patch.object(issuance, "confirm_close_on", confirm):
            progress = _execute(ledger_db, binding)
        assert progress.physical_removals == 1
        assert set(attempts) == {progress.close_id}
        if fail == "exhausted":
            assert progress.close is executor.CloseState.FAILED
            assert not progress.complete and progress.exit_code != 0
            assert len(attempts) == _policy().disposition_attempts
        elif fail == "unconfirmed":
            assert progress.close is executor.CloseState.UNKNOWN
            assert not progress.complete and progress.exit_code != 0
            assert len(attempts) == 1
        else:
            assert progress.closed
            assert len(attempts) == (2 if fail == "busy" else 1)
        with ledger_db.connection() as conn:
            assert conn.scalar(select(epochs.c.state)) == ("OPEN" if fail == "exhausted" else "CLOSED")

    def test_early_retirement_preserves_other_live_holder(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path, run_id="expired")
        digest = stage.store.store(b"shared")
        active = stage.activate(token=promoted(stage))
        cutoff = _finish(_Writer(ledger_db, active.binding, active.authority))
        other = staged(ledger_db, tmp_path, run_id="live")
        assert other.store.store(b"shared") == digest
        first = _execute(ledger_db, active.binding, cutoff=cutoff)
        assert len(first.retirements) == 1 and first.withdrawn
        assert first.physical_removals == 0 and first.epoch is None
        with ledger_db.connection() as conn:
            row = conn.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one()
            assert row.payloads_purged_at is not None and row.reproducibility_grade == Grade.ATTRIBUTABLE_ONLY
            assert conn.scalar(select(retirements.c.state)) == "DUE"
            assert conn.scalar(select(digests.c.state)) == "ACTIVE"
        assert other.store.retrieve(digest) == b"shared"
        other.retire_staging()
        second = _execute(ledger_db, active.binding, cutoff=cutoff)
        assert second.closed and second.physical_removals == 1
        assert not _file(active.binding, digest).exists()

    def test_fallback_caps_retirements_and_issuer_together(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, keys = _retired(ledger_db, tmp_path, b"a", b"b", b"c")
        cutoff = _cutoff(ledger_db)
        with patch.object(fcntl, "flock", side_effect=OSError(errno.ENOSYS, "unavailable")):
            first = _execute(ledger_db, binding, cutoff=cutoff)
        assert first.fallback is AdvisoryFallback.FLOCK
        assert len(first.retirements) == limits().fallback_batch_limit
        assert first.physical_removals == limits().fallback_batch_limit
        assert first.closed and first.more
        with ledger_db.connection() as conn:
            assert len(conn.execute(select(epochs)).all()) == 1
            assert len(conn.execute(select(reservations)).all()) == limits().fallback_batch_limit
        second = _execute(ledger_db, binding, cutoff=cutoff, cursor=first.cursor)
        assert second.physical_removals == len(keys) - first.physical_removals

    def test_quarantined_digest_never_issues(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"blocked")
        with ledger_db.write_connection() as conn:
            event = quarantine_on(
                conn, binding, sha256=key, incarnation=1, work_id="check", reason="closure_member_incarnation", actor_id="operator"
            )
        result = _execute(ledger_db, binding)
        assert result.quarantine_ids == (event,)
        with ledger_db.connection() as conn:
            assert conn.scalar(select(permits.c.state)) is None
        assert _file(binding, key).is_file()

    @pytest.mark.parametrize("when", ["before", "after"])
    def test_crossing_cutoff_reopens_only_for_disposition(self, ledger_db: LandscapeDB, tmp_path: Path, when: str) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"delayed")
        issue = effects.PayloadIssuer.issue
        dispatch = effects.PayloadIssuer.dispatch
        with one_clock(100.0, executor) as clock:

            def issue_once(owner: effects.PayloadIssuer, row: issuance.Reservation, *, issuance_id: str) -> issuance.Issuance:
                permit = issue(owner, row, issuance_id=issuance_id)
                # Dispatch is permitted just inside the ten-second batch, never at expiry.
                clock.return_value = 110.0 if when == "before" else 109.99
                return permit

            def dispatch_once(owner: effects.PayloadIssuer, permit: issuance.Issuance) -> effects.DefinitiveOutcome:
                outcome = dispatch(owner, permit)
                clock.return_value = 110.0
                return outcome

            with patch.object(effects.PayloadIssuer, "issue", issue_once), patch.object(effects.PayloadIssuer, "dispatch", dispatch_once):
                result = _execute(ledger_db, binding, policy=_POLICY)
        assert result.stopped and result.closed
        assert result.dispositions[0].state == ("UNSENT" if when == "before" else "REMOVED")
        assert _file(binding, key).exists() is (when == "before")
        assert result.physical_removals == (0 if when == "before" else 1)

    def test_split_group_resumes_in_keyset_pages(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, keys, cutoff = _connected(ledger_db, tmp_path)
        policy = replace(_policy(), arbitration=replace(limits(), batch_limit=1, fallback_batch_limit=1))
        cursor = None
        deleted: list[str] = []
        partial = False
        for _ in range(16):
            progress = _execute(ledger_db, binding, cutoff=cutoff, policy=policy, cursor=cursor)
            cursor = progress.cursor
            assert len(progress.dispositions) <= 1 and len(progress.retirements) <= 1
            deleted.extend(d.issuance.reservation.member.sha256 for d in progress.dispositions)
            with ledger_db.connection() as conn:
                if conn.scalar(select(work.c.work_id).where(work.c.state == "APPROVED")) is not None:
                    assert conn.scalar(select(permits.c.state)) is None
                    partial = True
                if conn.scalar(select(work.c.work_id).where(work.c.state == "COMPLETE")) is not None:
                    break
        assert partial and tuple(sorted(deleted)) == keys
        assert all(not _file(binding, key).exists() for key in keys)

    def test_unresolved_first_member_does_not_block_siblings(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, keys, cutoff = _connected(ledger_db, tmp_path)
        with patch.object(os, "unlink", side_effect=OSError(errno.EIO, "uncertain")):
            result = _execute(ledger_db, binding, cutoff=cutoff)
        (uncertain,) = result.unresolved
        assert uncertain.reservation.member.sha256 == keys[0]
        policy = replace(_policy(), page_size=1)
        cursor = result.cursor
        for _ in range(3):
            result = _execute(ledger_db, binding, cutoff=cutoff, policy=policy, cursor=cursor)
            cursor = result.cursor
        assert _file(binding, keys[0]).exists()
        assert all(not _file(binding, key).exists() for key in keys[1:])
        with ledger_db.connection() as conn:
            assert dict(conn.execute(select(permits.c.sha256, permits.c.state)).all()) == {
                keys[0]: "ISSUING",
                keys[1]: "REMOVED",
                keys[2]: "REMOVED",
            }

    def test_bounded_pass_stops_once_issued_work_is_all_that_remains(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, keys, cutoff = _connected(ledger_db, tmp_path)
        with patch.object(os, "unlink", side_effect=OSError(errno.EIO, "uncertain")):
            partial = _execute(ledger_db, binding, cutoff=cutoff)
        assert {item.sha256 for item in partial.pending_members} == set(keys)
        (original,) = partial.unresolved
        unrelated = staged(ledger_db, tmp_path, run_id="retired")
        other = unrelated.store.store(b"unrelated")
        unrelated.retire_staging()
        result = _pass(ledger_db, binding, cutoff=cutoff)
        assert len(result.batches) < 10 and not result.batches[-1].more
        assert not result.complete and result.exit_code != 0
        assert result.unresolved == (original,)
        assert result.pending_members == (original.reservation.member,)
        assert result.physical_removals == 3
        assert _file(binding, keys[0]).exists()
        assert all(not _file(binding, key).exists() for key in (other, *keys[1:]))
        assert not _pass(ledger_db, binding, cutoff=cutoff).complete

    def test_bounded_pass_honors_batch_budget_and_zeros_only_when_finished(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, keys = _retired(ledger_db, tmp_path, b"key 1", b"key 2", b"key 3")
        cutoff = _cutoff(ledger_db)
        with pytest.raises(PayloadLedgerError):
            _pass(ledger_db, binding, cutoff=cutoff, max_batches=0)
        first = _pass(ledger_db, binding, cutoff=cutoff, max_batches=1)
        assert not first.complete and first.exit_code != 0 and first.physical_removals == 1
        assert len(first.batches) == 1 and first.batches[-1].more
        second = _pass(ledger_db, binding, cutoff=cutoff)
        assert second.complete and second.exit_code == 0 and second.physical_removals == 2
        assert not second.pending_members and not second.unresolved
        assert all(not _file(binding, key).exists() for key in keys)

    def test_bounded_pass_retains_each_outstanding_issuance(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, _ = _retired(ledger_db, tmp_path, b"one", b"two")
        cutoff = _cutoff(ledger_db)
        with patch.object(os, "unlink", side_effect=OSError(errno.EIO, "uncertain")):
            first = _execute(ledger_db, binding, cutoff=cutoff)
            second = _execute(ledger_db, binding, cutoff=cutoff)
        assert len(first.unresolved) == 1 and len(second.unresolved) == 2
        with patch.object(os, "unlink") as unlink:
            result = _pass(ledger_db, binding, cutoff=cutoff)
        unlink.assert_not_called()
        assert len(result.batches) < 10 and not result.batches[-1].more
        assert result.unresolved == second.unresolved
        assert set(result.pending_members) == {request.reservation.member for request in second.unresolved}
        assert result.exit_code != 0 and not result.complete and result.physical_removals == 0

    def test_preexisting_quarantine_preserves_outstanding_request(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"blocked")
        with patch.object(os, "unlink", side_effect=OSError(errno.EIO, "uncertain")):
            original = _execute(ledger_db, binding)
        with ledger_db.write_connection() as conn:
            event = quarantine_on(
                conn, binding, sha256=key, incarnation=1, work_id="check", reason="closure_member_incarnation", actor_id="operator"
            )
        result = _execute(ledger_db, binding)
        assert result.unresolved == original.unresolved
        assert result.quarantine_ids == (event,) and result.exit_code != 0
        assert not result.more and not result.complete and _file(binding, key).exists()

    @pytest.mark.parametrize("active", [False, True])
    def test_retirement_contradiction_rechecked_after_rollback(self, ledger_db: LandscapeDB, tmp_path: Path, active: bool) -> None:
        if active:
            stage = staged(ledger_db, tmp_path)
            key = stage.store.store(b"contradiction")
            store = stage.activate(token=promoted(stage))
            binding = store.binding
            cutoff = _finish(_Writer(ledger_db, binding, store.authority))
        else:
            binding, (key,) = _retired(ledger_db, tmp_path, b"contradiction")
            cutoff = _cutoff(ledger_db)
        with ledger_db.write_connection() as conn:
            assert conn.scalar(select(digests.c.protection_hint)) == int(active)
            conn.execute(digests.update().where(digests.c.sha256 == key).values(protection_hint=int(not active)))
        with pytest.raises(PayloadRetirementContradiction) as refusal:
            _execute(ledger_db, binding, cutoff=cutoff)
        assert refusal.value.diagnostic.sha256 == key
        with ledger_db.connection() as conn:
            assert conn.scalar(select(quarantine.c.original_event_id).where(quarantine.c.sha256 == key)) is not None
            assert conn.scalar(select(retirements.c.retirement_id)) is None
            assert conn.scalar(select(runs.c.payloads_purged_at)) is None
            assert conn.scalar(select(permits.c.state)) is None
        assert _file(binding, key).is_file()

    def test_stop_after_pre_dispatch_stat_preserves_bytes(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"content")
        stop = Event()
        measure = effects._target_size

        def measure_then_stop(fd: int, key: str) -> int | None:
            result = measure(fd, key)
            stop.set()
            return result

        with patch.object(effects, "_target_size", measure_then_stop):
            result = _execute(ledger_db, binding, stop=stop)
        assert stop.is_set()
        assert result.stopped and result.closed
        assert _file(binding, digest).exists()
        assert result.dispositions[0].state == "UNSENT"
        assert _execute(ledger_db, binding).physical_removals == 1

    def test_rejected_activation_precedes_preference_write(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, _ = _retired(ledger_db, tmp_path, b"fixture")
        approval = replace(_approval(ledger_db, binding), activation_id="")
        with patch.object(arbitration, "_reserve_on", wraps=arbitration._reserve_on) as hint, pytest.raises(PayloadBindingError):
            executor.execute_purge_batch(
                ledger_db, binding, cutoff=_cutoff(ledger_db), actor_id="operator", qualification=approval, policy=_policy()
            )
        hint.assert_not_called()

    def test_one_page_window_eventually_settles_exact_member(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (digest,) = _retired(ledger_db, tmp_path, b"one")
        policy = replace(_policy(), page_size=1, max_pages=1)
        cutoff = _cutoff(ledger_db)
        cursor = None
        deleted = 0
        for _ in range(12):
            progress = _execute(ledger_db, binding, policy=policy, cursor=cursor, cutoff=cutoff)
            assert progress.pages <= 1
            deleted += progress.physical_removals
            cursor = progress.cursor
            if not progress.more:
                break
        assert deleted == 1 and not _file(binding, digest).exists()
        with ledger_db.connection() as conn:
            assert conn.scalar(select(work.c.state)) == "COMPLETE"

    def test_closed_grant_requires_release_before_retirement(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        parent = provision_payload_root(ledger_db, tmp_path / "payload")
        service = ShareGrants(ledger_db, provision_share_root(ledger_db, parent))
        grant = _issue(service)
        with service.hold(grant, owner_id="reader") as reader:
            service.close(grant)
            assert not _execute(ledger_db, service.binding).retirements
            assert _file(service.binding, reader.snapshot_sha256).exists()
        result = _execute(ledger_db, service.binding)
        assert result.closed and result.physical_removals == len(result.retirements)
        assert not _file(service.binding, grant.grant_hash).exists()
        assert all(item.candidate.holder.kind == "SHARE" for item in result.retirements)

    def test_reconcile_disambiguates_unowned_names_without_retirement(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path)
        protected = stage.store.store(b"run")
        store = stage.activate(token=promoted(stage))
        _finish(_Writer(ledger_db, store.binding, store.authority))
        orphan = _orphan(store.binding, b"unknown")
        stale = sha256(b"missing").hexdigest()
        keys = tuple(sorted((protected, orphan, stale)))
        result = _reconcile(ledger_db, store.binding, keys)
        assert result.closed and result.nominated == keys and not result.retirements
        assert result.physical_removals == 1 and result.removed_bytes == len(b"unknown")
        assert {d.issuance.reservation.member.sha256: d.state for d in result.dispositions} == {orphan: "REMOVED", stale: "ABSENT"}
        assert _file(store.binding, protected).read_bytes() == b"run"
        assert not _file(store.binding, orphan).exists()
        with ledger_db.connection() as conn:
            assert conn.scalar(select(runs.c.payloads_purged_at)) is None
            assert conn.scalar(select(retirements.c.retirement_id)) is None
            assert set(conn.scalars(select(work.c.kind))) == {"RECONCILE"}

    def test_reconcile_occupied_member_does_not_block_unrelated_nomination(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (occupied,) = _retired(ledger_db, tmp_path, b"frozen")
        plan = _approved(ledger_db, binding, occupied)
        unowned = _orphan(binding, b"other")
        keys = tuple(sorted((unowned, occupied)))
        result = _reconcile(ledger_db, binding, keys)
        assert result.nominated == keys and result.occupied == (occupied,)
        assert result.closed and result.physical_removals == 1
        assert _file(binding, occupied).exists() and not _file(binding, unowned).exists()
        with ledger_db.read_only_connection() as conn:
            assert closure.matches_closure_on(conn, binding, plan)
        assert _execute(ledger_db, binding).physical_removals == 1

    def test_reconcile_consumes_prefix_and_recovers_without_new_candidates(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        keys = tuple(sorted((_orphan(binding, b"first"), _orphan(binding, b"next"))))
        result = _reconcile(ledger_db, binding, keys, policy=replace(_policy(), max_pages=1))
        assert result.nominated == keys[:1] and result.more and len(result.pending) == 1
        assert not _execute(ledger_db, binding).dispositions
        recovery = _reconcile(ledger_db, binding, (), cursor=result.cursor)
        assert recovery.closed and recovery.physical_removals == 1 and not recovery.nominated
        assert not _file(binding, keys[0]).exists() and _file(binding, keys[1]).exists()
        final = _reconcile(ledger_db, binding, keys[len(result.nominated) :], cursor=recovery.cursor)
        assert final.nominated == keys[1:] and final.physical_removals == 1

    def test_reconcile_recovered_nomination_not_reissued(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        key = _orphan(binding, b"one")
        with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "blocked")):
            result = _reconcile(ledger_db, binding, (key,))
        assert result.closed and not result.physical_removals
        with patch.object(os, "unlink", wraps=os.unlink) as unlink:
            again = _reconcile(ledger_db, binding, (key,))
        assert again.physical_removals == 1 and again.nominated == (key,)
        assert unlink.call_count == 1
        assert len(again.dispositions) == 1

    def test_reconcile_rejects_invalid_or_unbounded_pages(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        keys = tuple(sorted((_orphan(binding, b"a"), _orphan(binding, b"b"))))
        for page, limit in ((keys * 2, 5), (keys[::-1], 5), (("invalid",), 5), (keys, 1)):
            with pytest.raises(PayloadLedgerError):
                _reconcile(ledger_db, binding, page, policy=replace(_policy(), page_size=limit))
        with ledger_db.connection() as conn:
            assert conn.scalar(select(work.c.work_id)) is None
        assert all(_file(binding, key).exists() for key in keys)

    @pytest.mark.parametrize("reconcile", [False, True])
    def test_takeover_confirms_proof_and_new_issuance_before_successor_send(
        self, ledger_db: LandscapeDB, tmp_path: Path, reconcile: bool
    ) -> None:
        approval, request = _outstanding(ledger_db, tmp_path, reconcile=reconcile)
        proof = _attestation(request)
        real_unlink = os.unlink
        transferred = issuance.confirm_transfer_on
        confirmations: list[issuance.Reservation] = []

        def verify(pending: issuance.Issuance) -> issuance.D17Proof:
            require_no_active_transaction(ledger_db.engine)
            assert pending == request
            with ledger_db.connection() as conn:
                assert issuance.confirm_pending_on(conn, request)
            return proof

        def confirm(conn: Connection, row: issuance.Reservation, *, proof: issuance.D17Proof) -> bool:
            assert transferred(conn, row, proof=proof)
            confirmations.append(row)
            return True

        def send(path: str, *, dir_fd: int) -> None:
            require_no_active_transaction(ledger_db.engine)
            (new,) = confirmations
            assert new.member == request.reservation.member and path == new.member.sha256
            assert new.epoch != request.reservation.epoch
            with ledger_db.connection() as conn:
                old = conn.execute(select(permits).where(permits.c.issuance_id == request.issuance_id)).one()
                assert old.state == "RESOLVED" and old.proof_json == proof.evidence(new.epoch)
                fresh = conn.execute(select(permits).where(permits.c.state == "ISSUING")).one()
                assert fresh.epoch_id == new.epoch.epoch_id and fresh.issuance_id != request.issuance_id
            real_unlink(path, dir_fd=dir_fd)

        with (
            _supervised(approval, verify) as qualified,
            patch.object(issuance, "confirm_transfer_on", side_effect=confirm),
            patch.object(os, "unlink", side_effect=send) as unlink,
        ):
            result = _recover(qualified, reconcile=reconcile)
        assert unlink.call_count == 1 and result.physical_removals == 1
        assert result.closed and result.complete and result.exit_code == 0
        assert result.resolved == (request,) and not result.unresolved and not result.pending_members

    @pytest.mark.parametrize("fault", ["no_evidence", "owner", "request", "activation", "quarantine"])
    def test_takeover_requires_current_bound_evidence(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        approval, request = _outstanding(ledger_db, tmp_path)
        key = request.reservation.member.sha256

        def verify(pending: issuance.Issuance) -> issuance.D17Proof | None:
            require_no_active_transaction(ledger_db.engine)
            assert pending == request and fault != "activation"
            if fault == "no_evidence":
                return None
            if fault == "owner":
                wrong = replace(pending.reservation.epoch, epoch_id="other")
                return _attestation(replace(pending, reservation=replace(pending.reservation, epoch=wrong)))
            if fault == "request":
                return _attestation(replace(pending, issuance_id="other"))
            with ledger_db.write_connection() as conn:
                quarantine_on(
                    conn,
                    approval.binding,
                    sha256=key,
                    incarnation=1,
                    work_id="check",
                    reason="closure_member_incarnation",
                    actor_id="operator",
                )
            return _attestation(pending)

        with _supervised(approval, verify) as qualified, patch.object(os, "unlink") as unlink:
            result = _recover(replace(qualified, activation_id="other") if fault == "activation" else qualified)
        unlink.assert_not_called()
        assert not result.complete and result.exit_code != 0 and not result.more
        assert result.unresolved == (request,) and not result.resolved
        if fault == "quarantine":
            assert result.quarantine_ids
        with ledger_db.connection() as conn:
            assert issuance.confirm_pending_on(conn, request)
        assert _file(approval.binding, key).is_file()

    @pytest.mark.parametrize("lost", [False, True])
    def test_takeover_rechecks_unknown_transfer_without_reapplying(self, ledger_db: LandscapeDB, tmp_path: Path, lost: bool) -> None:
        approval, request = _outstanding(ledger_db, tmp_path)
        real_confirm = issuance.confirm_transfer_on
        confirmed: list[issuance.Reservation] = []

        def confirm(conn: Connection, reservation: issuance.Reservation, *, proof: issuance.D17Proof) -> bool:
            assert real_confirm(conn, reservation, proof=proof)
            confirmed.append(reservation)
            return not lost and len(confirmed) > 1

        with (
            _supervised(approval, _attestation) as qualified,
            patch.object(issuance, "confirm_transfer_on", side_effect=confirm),
            patch.object(issuance, "transfer_on", wraps=issuance.transfer_on) as transfer,
            patch.object(os, "unlink", wraps=os.unlink) as unlink,
        ):
            result = _recover(qualified)
        assert transfer.call_count == 1
        assert 2 <= len(confirmed) <= 1 + _policy().disposition_attempts and len(set(confirmed)) == 1
        assert result.complete is (not lost)
        assert result.physical_removals == unlink.call_count == int(not lost)
        if lost:
            assert result.exit_code != 0 and not result.resolved
            assert result.unconfirmed_transfers == (request,)
            with ledger_db.connection() as conn:
                assert conn.scalar(select(permits.c.state)) == "RESOLVED"
                assert conn.scalar(select(digests.c.state)) == "DELETING"
        else:
            assert result.resolved == (request,)

    def test_takeover_stop_after_transfer_retains_history_and_deleting(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        approval, request = _outstanding(ledger_db, tmp_path)
        member = request.reservation.member
        _file(approval.binding, member.sha256).unlink()
        stop = Event()
        confirmed = issuance.confirm_transfer_on

        def pause(conn: Connection, current: issuance.Reservation, *, proof: issuance.D17Proof) -> bool:
            assert confirmed(conn, current, proof=proof)
            stop.set()
            return True

        with (
            _supervised(approval, _attestation) as qualified,
            patch.object(issuance, "confirm_transfer_on", side_effect=pause),
            patch.object(os, "unlink") as unlink,
        ):
            result = _recover(qualified, stop=stop)
        unlink.assert_not_called()
        assert result.stopped and result.closed and result.exit_code != 0
        assert result.resolved == (request,) and result.pending_members == (member,) and not result.unresolved
        with ledger_db.connection() as conn:
            assert conn.execute(select(permits.c.issuance_id, permits.c.state)).all() == [(request.issuance_id, "RESOLVED")]
            assert conn.scalar(select(digests.c.state)) == "DELETING"
        borrower = staged(ledger_db, tmp_path, run_id="borrower")
        # One try: a run waits here, because the process that holds the removal is this one and lives.
        with pytest.raises(PayloadProtectionError, match="frozen"):
            borrower.store._ledger._acquire({member.sha256: b"original"}, deadline=monotonic() + 20, deferred=False)
        with ledger_db.connection() as conn:
            for table in (attempts, claims, publications):
                assert conn.scalar(select(table.c.holder_id).where(table.c.holder_id == "borrower")) is None
        again = _execute(ledger_db, approval.binding)
        assert again.closed and again.complete and again.absent == 1 and not again.physical_removals
        assert again.dispositions[0].issuance.issuance_id != request.issuance_id

    def test_exact_full_last_page_does_not_require_another_batch(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, _ = _retired(ledger_db, tmp_path, b"sole")
        result = _pass(ledger_db, binding, cutoff=_cutoff(ledger_db), max_batches=1)
        assert result.physical_removals == 1 and not result.batches[-1].more
        assert result.complete and result.exit_code == 0

    def test_reconcile_last_issued_page_is_blocked_without_busy_loop(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        approval, request = _outstanding(ledger_db, tmp_path, reconcile=True)
        result = _reconcile(ledger_db, approval.binding, (), policy=replace(_policy(), page_size=1))
        assert result.unresolved == (request,) and result.blocked
        assert not result.complete and not result.more

    def test_transfer_cannot_reapply_on_superseded_proof(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        approval, pending = _outstanding(ledger_db, tmp_path)
        competing = _attestation(pending)

        def supersede(request: issuance.Issuance) -> issuance.D17Proof:
            require_no_active_transaction(ledger_db.engine)
            assert pending == request
            with ledger_db.write_connection() as conn:
                successor = issuance.open_epoch_on(conn, approval.binding, epoch_id="peer", executor_id="peer-id", storage="local")
                issuance.transfer_on(conn, approval.binding, request.reservation, successor, proof=competing)
            return competing

        with _supervised(approval, supersede) as qualified, patch.object(os, "unlink") as unlink:
            result = _recover(qualified)
        unlink.assert_not_called()
        assert not result.complete and not result.resolved
        assert result.superseded == (pending,) and not result.unresolved
        with ledger_db.connection() as conn:
            assert conn.scalar(select(permits.c.state)) == "RESOLVED"
            assert conn.scalar(select(digests.c.purge_epoch)) == "peer"

    @pytest.mark.parametrize("prior_failure", [True, False])
    def test_bounded_pass_never_reissues_a_failed_member_before_unrelated_due_work(
        self, ledger_db: LandscapeDB, tmp_path: Path, prior_failure: bool
    ) -> None:
        binding, keys = _retired(ledger_db, tmp_path, b"one", b"two")
        policy = replace(_policy(), page_size=1, arbitration=replace(limits(), batch_limit=1, fallback_batch_limit=1))
        seen: list[str] = []
        original = os.unlink

        def refuse_first(path: str, *, dir_fd: int) -> None:
            seen.append(path)
            if path == min(keys):
                raise PermissionError(errno.EACCES, "retained for a later pass")
            original(path, dir_fd=dir_fd)

        with patch.object(os, "unlink", side_effect=refuse_first):
            if prior_failure:
                prior = _execute(ledger_db, binding, policy=policy)
                assert seen == [min(keys)] and not prior.complete
                seen.clear()
            result = executor.execute_purge_pass(
                ledger_db,
                binding,
                actor_id="operator",
                cutoff=_cutoff(ledger_db),
                qualification=_approval(ledger_db, binding),
                max_batches=8,
                policy=policy,
            )
        assert seen == sorted(keys)
        assert len(result.batches) < 8 and not result.complete and result.exit_code != 0
        assert result.physical_removals == 1 and len(result.pending_members) == 1
        assert result.pending_members[0].sha256 == min(keys)
        assert _pass(ledger_db, binding, cutoff=_cutoff(ledger_db)).complete


class TestSQLiteExecutor(ExecutorCases):
    """SQLite exercises the shared cases on an actual file-backed database."""
