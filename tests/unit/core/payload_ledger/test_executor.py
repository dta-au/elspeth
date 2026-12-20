"""Bounded private purges use only provisioned, disposable test directories."""

from __future__ import annotations

import errno
import fcntl
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts import RunStatus
from elspeth.contracts.enums import NodeType
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_epochs_table as epochs
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, closure, effects, executor, issuance
from elspeth.core.payload_ledger.arbitration import PayloadContentionError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.discovery import PurgeCursor
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_transaction
from elspeth.core.payload_ledger.liveness import AdvisoryFallback
from elspeth.core.payload_ledger.protection import quarantine_on
from elspeth.core.payload_ledger.retirement import retire_on, retirement_page_on
from tests.fixtures.landscape import make_factory, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.payload_ledger.test_arbitration import limits, purge
from tests.unit.core.payload_ledger.test_closure import _drive, _start
from tests.unit.core.payload_ledger.test_effects import _local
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
    with purge(db, binding) as scope:
        return executor.PurgeQualification(
            db=db, binding=binding, storage=effects.StorageProfile.LOCAL, mount=effects.observe_mount(scope), activation_id="fixture"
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


def _connected(db: LandscapeDB, tmp_path: Path) -> tuple[PayloadBinding, tuple[str, ...], datetime]:
    """Two actual source outputs depend on the same classification input."""
    store = active_run_payload(db, tmp_path / "payload", "run")
    token = store.authority.token
    assert token is not None
    factory = make_factory(db, payload_store=store)
    register_test_node(factory.data_flow, store.run_id, "source", node_type=NodeType.SOURCE, plugin_name="loader")
    source = {"source_plugin": "loader"}
    refs = [stable_hash(source)]
    for count in (2, 4):
        output = {"count": count}
        op = factory.execution.begin_operation("source", "source_load", coordination_token=token, input_data=source)
        factory.execution.complete_operation(op.operation_id, "completed", coordination_token=token, output_data=output, duration_ms=1)
        refs.append(stable_hash(output))
    cutoff = _finish(_Writer(db, store.binding, store.authority))
    return store.binding, tuple(sorted(refs)), cutoff


class ExecutorCases:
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
        assert first.unresolved[0].reservation.member.sha256 == digest
        assert first.physical_removals == second.physical_removals == 0
        with ledger_db.connection() as conn:
            assert conn.execute(select(permits.c.state)).all() == [("ISSUING",)]
            assert conn.scalar(select(digests.c.state)) == "DELETING"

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
            assert len(attempts) == _policy().disposition_attempts
        elif fail == "unconfirmed":
            assert progress.close is executor.CloseState.UNKNOWN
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
        policy = _policy()
        issue = effects.PayloadIssuer.issue
        dispatch = effects.PayloadIssuer.dispatch
        with patch.object(arbitration, "monotonic", return_value=100.0) as clock:

            def issue_once(owner: effects.PayloadIssuer, row: issuance.Reservation, *, issuance_id: str) -> issuance.Issuance:
                permit = issue(owner, row, issuance_id=issuance_id)
                if when == "before":
                    clock.return_value += policy.batch_seconds + 1
                return permit

            def dispatch_once(owner: effects.PayloadIssuer, permit: issuance.Issuance) -> effects.DefinitiveOutcome:
                outcome = dispatch(owner, permit)
                clock.return_value += policy.batch_seconds + 1
                return outcome

            with patch.object(effects.PayloadIssuer, "issue", issue_once), patch.object(effects.PayloadIssuer, "dispatch", dispatch_once):
                result = _execute(ledger_db, binding, policy=policy)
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


class TestSQLiteExecutor(ExecutorCases):
    """SQLite exercises the shared cases on an actual file-backed database."""
