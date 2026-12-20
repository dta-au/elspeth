"""Direct-child death and independent local request evidence, on disposable stores."""

from __future__ import annotations

import errno
import os
import signal
import socket
from dataclasses import replace
from datetime import timedelta
from multiprocessing import get_context
from multiprocessing.connection import Connection
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_admission import ClaimRequest
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadPermitState
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, closure, effects, issuance, supervision
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_transaction
from elspeth.core.payload_ledger.protection import PayloadProtectionError
from tests.unit.core.payload_ledger import test_executor
from tests.unit.core.payload_ledger.test_arbitration import purge
from tests.unit.core.payload_ledger.test_closure import _drive
from tests.unit.core.payload_ledger.test_effects import _local
from tests.unit.core.payload_ledger.test_executor import _approval, _approved, _connected, _execute, _file, _policy, _recover, _retired
from tests.unit.core.payload_ledger.test_issuance import _holder

pytestmark = pytest.mark.timing_sensitive
ledger_db = test_executor.ledger_db


def _child(
    url: str,
    binding: PayloadBinding,
    plan: closure.ClosurePlan,
    reporter: supervision.LocalReporter,
    action: str,
    barrier: Connection,
) -> None:
    with LandscapeDB.from_url(url) as db, purge(db, binding) as scope:
        assert barrier.poll(30) and barrier.recv_bytes() == b"watched"
        issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="child", local=_local(scope))
        with durable_transaction(
            db, transaction=scope.transaction, confirm=lambda c: closure.matches_closure_on(c, binding, updated)
        ) as conn:
            updated, page = closure.admit_page_on(conn, binding, plan, epoch=issuer.epoch, limit=scope.batch_limit)
        if action == "race":
            transferred, reservation, _ = page
            barrier.send_bytes(b"reserved")
            assert barrier.poll(30) and barrier.recv_bytes() == b"transferred"
            with pytest.raises(issuance.PayloadIssuanceError):
                issuer.issue(transferred, issuance_id="lost-race")
        else:
            (reservation,) = page
        if action in {"lost_reply", "unjoined"}:
            with patch.object(issuance, "confirm_issuance_on", return_value=False), pytest.raises(PayloadCommitUnknown):
                issuer.issue(reservation, issuance_id="child-request")
            permit = issuer.unconfirmed
            assert permit is not None
            with pytest.raises(PayloadLedgerError):
                issuer.dispatch(permit)
            if action == "unjoined":
                barrier.send_bytes(b"blocked")
                assert barrier.poll(30), "parent never stopped the original unjoined issuer"
        else:
            permit = issuer.issue(reservation, issuance_id="child-request")
        if action == "returned":
            issuer.dispatch(permit)
        elif action == "ambiguous":
            with patch.object(os, "unlink", side_effect=OSError(errno.EIO, "uncertain")), pytest.raises(effects.EffectUnresolved):
                issuer.dispatch(permit)
        elif action == "interrupted":
            unlink = os.unlink

            def pause_after_removal(name: str, *, dir_fd: int) -> None:
                unlink(name, dir_fd=dir_fd)
                barrier.send_bytes(b"blocked")
                assert barrier.poll(30), "parent never stopped the interrupted call"

            with patch.object(os, "unlink", side_effect=pause_after_removal):
                issuer.dispatch(permit)
        joined = issuer.join()
        assert not reporter.record(replace(joined), permit.issuance_id)
        assert not reporter.record(joined, "another-request")
        reported = reporter.record(joined, permit.issuance_id)
        with (
            patch.object(arbitration, "monotonic", return_value=scope.deadline + 1),
            pytest.raises(arbitration.PayloadDeadlineError),
            scope.transaction(),
        ):
            pytest.fail("expired issuer retained transaction authority")
    # Let the advisory lock go and the database close before the parent
    # checks for death. A live child is still insufficient after both.
    with barrier:
        barrier.send_bytes(b"reported" if reported else b"blocked")
        assert barrier.poll(30), "parent never completed the scheduled stop"


def _race_issuance(
    db: LandscapeDB, binding: PayloadBinding, work_id: str, supervisor: supervision.LocalSupervisor, barrier: Connection
) -> issuance.Issuance:
    """The parent wins one key before ISSUING and loses another afterwards."""
    assert barrier.poll(30) and barrier.recv_bytes() == b"reserved"
    with purge(db, binding) as scope:
        assert scope.lock_report.fallback is not None
        owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="parent", local=_local(scope))
        with durable_transaction(db, transaction=scope.transaction, confirm=lambda c: issuance.confirm_reservation_on(c, early)) as conn:
            first, second, third = issuance.held_reservations_on(conn, binding, work_id=work_id, limit=3)
            early = issuance.transfer_on(conn, binding, first, owner.epoch)
        barrier.send_bytes(b"transferred")
        assert barrier.poll(30) and barrier.recv_bytes() == b"reported"
        with scope.transaction() as conn:
            request = issuance.pending_issuance_on(conn, binding, second)
        assert request is not None and supervisor.proof_for(request) is None
        with durable_transaction(db, transaction=scope.transaction, confirm=lambda c: issuance.confirm_reservation_on(c, late)) as conn:
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.transfer_on(conn, binding, second, owner.epoch)
            late = issuance.transfer_on(conn, binding, third, owner.epoch)
        joined = owner.join()
        with durable_transaction(
            db, transaction=scope.transaction, confirm=lambda c: issuance.confirm_close_on(c, owner.epoch, close_id="pause")
        ) as conn:
            issuance.close_epoch_on(conn, binding, joined, close_id="pause")
    with db.read_only_connection() as conn:
        assert issuance.confirm_pending_on(conn, request)
        assert conn.execute(select(permits.c.issuance_id)).scalars().all() == [request.issuance_id]
        assert conn.execute(select(digests.c.state, digests.c.purge_epoch).order_by(digests.c.sha256)).all() == [
            ("DELETING", epoch) for epoch in ("parent", "child", "parent")
        ]
    return request


def _stop_at_barrier(
    db: LandscapeDB,
    binding: PayloadBinding,
    plan: closure.ClosurePlan,
    supervisor: supervision.LocalSupervisor,
    action: str,
) -> issuance.Issuance:
    context = get_context("spawn")
    url = db.engine.url.render_as_string(hide_password=False)
    parent, child = context.Pipe()
    with parent, child:
        process = context.Process(target=_child, args=(url, binding, plan, supervisor.reporter, action, child))
        process.start()
        try:
            child.close()
            assert process.pid is not None
            supervisor.watch(process.pid)
            parent.send_bytes(b"watched")
            if action == "race":
                return _race_issuance(db, binding, plan.work_id, supervisor, parent)
            assert parent.poll(30)
            assert parent.recv_bytes() == (b"blocked" if action in {"ambiguous", "interrupted", "unjoined"} else b"reported")
            with db.write_connection() as conn:
                (held,) = issuance.held_reservations_on(conn, binding, work_id=plan.work_id, limit=1)
                request = issuance.pending_issuance_on(conn, binding, held)
            assert request is not None
            assert supervisor.proof_for(request) is None
            if action == "unsent":
                stalled = _recover(replace(_approval(db, binding), supervisor=supervisor))
                assert stalled.fallback is None and stalled.unresolved == (request,)
                assert not stalled.resolved and not stalled.dispositions
            with pytest.raises(PayloadLedgerError):
                supervisor.watch(process.pid)
        finally:
            if process.is_alive():
                process.kill()
            process.join(20)
            assert process.exitcode == -signal.SIGKILL
            process.close()
    return request


class SupervisorCases:
    def test_stalled_epoch_refuses_takeover_until_proven_dead(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, keys, cutoff = _connected(ledger_db, tmp_path)
        prepared = _execute(ledger_db, binding, cutoff=cutoff, policy=replace(_policy(), max_pages=1))
        assert tuple(receipt.candidate.sha256 for receipt in prepared.retirements) == keys
        (partial,) = prepared.pending
        plan = _drive(ledger_db, binding, partial)
        approval = _approval(ledger_db, binding)
        with supervision.LocalSupervisor(binding=binding, activation_id=approval.activation_id, mount=approval.mount) as supervisor:
            request = _stop_at_barrier(ledger_db, binding, plan, supervisor, "race")
            assert all(_file(binding, key).is_file() for key in keys)
            assert supervisor.proof_for(request) is not None
            result = _recover(replace(approval, supervisor=supervisor))
            assert result.complete and result.resolved == (request,)
            assert result.physical_removals == len(keys) and not result.unresolved
            assert all(not _file(binding, key).exists() for key in keys)
            assert all(outcome.issuance.issuance_id != request.issuance_id for outcome in result.dispositions)

    @pytest.mark.parametrize("action", ["unsent", "returned", "ambiguous", "interrupted", "lost_reply", "unjoined"])
    def test_exit_and_joined_call_are_both_required(self, ledger_db: LandscapeDB, tmp_path: Path, action: str) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"supervised")
        plan = _approved(ledger_db, binding, key)
        approval = _approval(ledger_db, binding)
        with supervision.LocalSupervisor(binding=binding, activation_id=approval.activation_id, mount=approval.mount) as supervisor:
            assert supervisor.matches(binding=binding, activation_id=approval.activation_id, mount=approval.mount)
            assert not supervisor.matches(binding=binding, activation_id="other", mount=approval.mount)
            assert not supervisor.matches(
                binding=replace(binding, root_id="other"), activation_id=approval.activation_id, mount=approval.mount
            )
            assert not supervisor.matches(binding=binding, activation_id=approval.activation_id, mount=replace(approval.mount, mount_id=0))
            with pytest.raises(PayloadLedgerError):
                supervisor.watch(os.getpid())
            request = _stop_at_barrier(ledger_db, binding, plan, supervisor, action)
            assert supervisor.proof_for(replace(request, issuance_id="different")) is None
            assert supervisor.proof_for(replace(request, issued_at=request.issued_at + timedelta(microseconds=1))) is None
            child = supervisor._child
            assert child is not None
            with patch.object(supervisor, "_child", replace(child, start_ticks=child.start_ticks + 1)):
                assert supervisor.proof_for(request) is None
            proof = supervisor.proof_for(request)
            if action in {"ambiguous", "interrupted", "unjoined"}:
                assert proof is None
            else:
                assert proof is not None and proof.drain.issuance == request
                assert proof.drain.verifier_id == ("joined-local-returned" if action == "returned" else "joined-local-unsent")
                assert proof.exit.epoch == request.reservation.epoch
                assert proof == supervisor.proof_for(request)
            assert _file(binding, key).exists() is (action not in {"returned", "interrupted"})
            with ledger_db.read_only_connection() as conn:
                assert issuance.confirm_pending_on(conn, request)
            if action != "returned":
                self._check_recovery(ledger_db, supervisor, request, ready=action in {"unsent", "lost_reply"})
        assert supervisor.proof_for(request) is None

    @staticmethod
    def _check_recovery(db: LandscapeDB, supervisor: supervision.LocalSupervisor, request: issuance.Issuance, *, ready: bool) -> None:
        binding = request.reservation.epoch.binding
        approval = replace(_approval(db, binding), supervisor=supervisor)
        unlink = os.unlink

        def observe(name: str, *, dir_fd: int) -> None:
            require_no_active_transaction(db.engine)
            assert name == request.reservation.member.sha256
            with db.read_only_connection() as conn:
                old = conn.execute(select(permits).where(permits.c.issuance_id == request.issuance_id)).one()
                fresh = conn.execute(select(permits).where(permits.c.state == "ISSUING")).one()
                assert old.state == "RESOLVED" and old.proof_json is not None
                assert fresh.issuance_id != old.issuance_id and fresh.epoch_id != old.epoch_id
            unlink(name, dir_fd=dir_fd)

        with patch.object(os, "unlink", side_effect=observe) as send:
            wrong_activation = _recover(replace(approval, activation_id="other"))
            assert wrong_activation.unresolved == (request,)
            send.assert_not_called()
            result = _recover(approval)
        assert result.physical_removals == send.call_count == int(ready)
        assert result.complete is ready
        assert result.unresolved == (() if ready else (request,))
        assert result.resolved == ((request,) if ready else ())
        with db.read_only_connection() as conn:
            assert issuance.confirm_pending_on(conn, request) is not ready

    @pytest.mark.parametrize("fault", ["unattributed", "wrong_sender", "extra_packet"])
    def test_invalid_report_permanently_refuses_drain(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"credentials")
        plan = _approved(ledger_db, binding, key)
        approval = _approval(ledger_db, binding)
        with supervision.LocalSupervisor(binding=binding, activation_id=approval.activation_id, mount=approval.mount) as supervisor:
            if fault == "unattributed":
                supervisor._receiver.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 0)
            elif fault == "extra_packet":
                supervisor.reporter._sender.send(b"unexpected")
            request = _stop_at_barrier(ledger_db, binding, plan, supervisor, "unsent")
            child = supervisor._child
            assert child is not None
            observed = replace(child, pid=os.getpid()) if fault == "wrong_sender" else child
            with patch.object(supervisor, "_child", observed):
                assert supervisor.proof_for(request) is None
            assert supervisor.proof_for(request) is None

    def test_transferred_then_closed_retains_issued_history(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, b"transfer then yield")
        plan = _approved(ledger_db, binding, key)
        approval = _approval(ledger_db, binding)
        with supervision.LocalSupervisor(binding=binding, activation_id=approval.activation_id, mount=approval.mount) as supervisor:
            request = _stop_at_barrier(ledger_db, binding, plan, supervisor, "returned")
            assert request.reservation.original_receipt is not None and not _file(binding, key).exists()
            proof = supervisor.proof_for(request)
            assert proof is not None
            with purge(ledger_db, binding) as scope:
                owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="successor", local=_local(scope))
                with durable_transaction(
                    ledger_db, transaction=scope.transaction, confirm=lambda c: issuance.confirm_transfer_on(c, moved, proof=proof)
                ) as conn:
                    moved = issuance.transfer_on(conn, binding, request.reservation, owner.epoch, proof=proof)
                with scope.transaction() as conn:
                    assert issuance.pending_issuance_on(conn, binding, moved) is None
                joined = owner.join()
                with durable_transaction(
                    ledger_db, transaction=scope.transaction, confirm=lambda c: issuance.confirm_close_on(c, owner.epoch, close_id="yield")
                ) as conn:
                    issuance.close_epoch_on(conn, binding, joined, close_id="yield")
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_close_on(conn, owner.epoch, close_id="yield")
            assert conn.execute(select(digests.c.state, digests.c.byte_receipt, digests.c.purge_epoch)).one() == (
                "DELETING",
                request.reservation.original_receipt,
                owner.epoch.epoch_id,
            )
            assert issuance.confirm_disposition_on(conn, request, state=PayloadPermitState.RESOLVED, disposition_id=proof.disposition_id)
            assert conn.execute(select(permits.c.issuance_id, permits.c.state)).one() == (request.issuance_id, "RESOLVED")
        holder = _holder(ledger_db, binding)
        with ledger_db.write_connection() as conn, pytest.raises(PayloadProtectionError):
            claim_on(conn, binding, holder, attempt_id="a" * 32, members=(ClaimRequest(key, False),))
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(claims).where(claims.c.attempt_id == "a" * 32)).first() is None
            assert conn.execute(select(attempts).where(attempts.c.attempt_id == "a" * 32)).first() is None
            assert conn.execute(select(publications).where(publications.c.holder_id == holder.holder.holder_id)).first() is None
        (completion,) = _execute(ledger_db, binding).dispositions
        assert completion.state is PayloadPermitState.ABSENT and completion.issuance.issuance_id != request.issuance_id


class TestSQLiteSupervisor(SupervisorCases):
    pass
