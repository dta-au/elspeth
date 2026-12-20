"""Effects run only on disposable local roots bound to disposable ledgers."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.payload_admission import ClaimRequest, PendingAttempt
from elspeth.contracts.payload_identity import PayloadHolderKind, PayloadLedgerError
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadDigestState, PayloadPermitState, PayloadReservationOrigin
from elspeth.core.landscape.schema import payload_audit_events_table as audit_events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_reconciliation_table as nominations
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import effects, issuance
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, PayloadDeadlineError, arbitrate
from elspeth.core.payload_ledger.attempts import abort_on, claim_on, reap_on
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_transaction
from elspeth.core.payload_ledger.liveness import LockMode, NestedAcquisitionError
from elspeth.core.payload_ledger.protection import PayloadProtectionError
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.unit.core.payload_ledger.test_arbitration import limits, purge, writer
from tests.unit.core.payload_ledger.test_issuance import _death, _local_identity, _plan, _prior_reservation, _quarantine, reserve_for_test

_SHA = "ab" * 32


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@pytest.fixture
def scope(ledger_db: LandscapeDB, tmp_path: Path) -> Iterator[ArbitrationScope]:
    binding = provision_payload_root(ledger_db, tmp_path / "root")
    with purge(ledger_db, binding) as active:
        yield active


@pytest.fixture
def canonical(scope: ArbitrationScope) -> Path:
    shard = scope.binding.root / _SHA[:2]
    shard.mkdir(mode=0o700)
    canonical = shard / _SHA
    canonical.write_bytes(b"bytes")
    return canonical


def test_nomination_preserves_every_name(scope: ArbitrationScope, canonical: Path, tmp_path: Path) -> None:
    root = scope.binding.root
    shard = canonical.parent
    unknown = (".ab.bad.tmp", _SHA.upper(), "bc" * 32, "a", _SHA + "0")
    for name in unknown:
        (shard / name).write_bytes(b"other")
    (shard / ("ab" + "1" * 62)).symlink_to(canonical)
    (shard / ("ab" + "2" * 62)).mkdir()
    (shard / ("ab" + "3" * 62)).hardlink_to(shard / "a")
    (root / "ff").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / ("ff" * 32)).write_bytes(b"outside")
    (root / "ZZ").mkdir()
    (root / "ZZ" / _SHA).write_bytes(b"nested")
    (root / "bc").write_bytes(b"wrong type")
    before = set(root.rglob("*"))
    with patch.object(os, "unlink", side_effect=AssertionError("enumeration cannot delete")):
        observed = list(effects.nominate(scope.binding))
    assert [m.sha256 for m in observed if isinstance(m, effects.CanonicalNomination)] == [_SHA]
    assert {m.name for m in observed if isinstance(m, effects.UnattributedName)} == {
        *unknown,
        "ff",
        "ZZ",
        "bc",
        *("ab" + c * 62 for c in "123"),
    }
    assert set(root.rglob("*")) == before
    with pytest.raises(PayloadBindingError):
        list(effects.nominate(replace(scope.binding, root_id="0" * 32)))


def _attempts(scope: ArbitrationScope) -> tuple[PendingAttempt, PendingAttempt]:
    with scope.transaction() as conn:
        authority = reserve_holder_on(
            conn,
            scope.binding,
            kind=PayloadHolderKind.RUN,
            holder_id="owner",
            owner_id="worker",
            request_id="reservation",
            expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
        )

        def acquire() -> PendingAttempt:
            return claim_on(conn, scope.binding, authority, attempt_id=uuid4().hex, members=(ClaimRequest(_SHA, True),))

        return acquire(), acquire()


def _temp(scope: ArbitrationScope, pending: PendingAttempt) -> effects.TempCleanup:
    member = pending.members[0]
    assert member.temp_id is not None
    return effects.TempCleanup(
        namespace=scope.binding.namespace,
        attempt_id=pending.attempt_id,
        sha256=member.sha256,
        incarnation=member.incarnation,
        temp_id=member.temp_id,
        disposition_id="abort",
    )


def _local(scope: ArbitrationScope) -> effects.LocalQualification:
    # Approval is limited to this fixture's disposable root and active scope.
    return effects.LocalQualification(scope=scope, mount=effects.observe_mount(scope))


def test_cleanup_requires_committed_exact_invalidation_and_handles_late_temp(scope: ArbitrationScope, canonical: Path) -> None:
    pending, other = _attempts(scope)
    local = _local(scope)
    evidence = _temp(scope, pending)
    own = canonical.with_name(f".{_SHA}.{evidence.temp_id}.tmp")
    peer = canonical.with_name(f".{_SHA}.{other.members[0].temp_id}.tmp")
    own.write_bytes(b"own")
    peer.write_bytes(b"peer")
    with pytest.raises(PayloadLedgerError):
        effects.cleanup_temp(scope, evidence, local=local)
    with scope.transaction() as conn:
        abort_on(conn, scope.binding, pending, disposition_id="abort")
        with pytest.raises(NestedAcquisitionError):
            effects.cleanup_temp(scope, evidence, local=local)
        conn.rollback()
    with pytest.raises(PayloadLedgerError):
        effects.cleanup_temp(scope, evidence, local=local)
    with scope.transaction() as conn:
        abort_on(conn, scope.binding, pending, disposition_id="abort")
    assert other.members[0].temp_id is not None
    for wrong in (
        replace(evidence, namespace="other"),
        replace(evidence, sha256="ab" + "0" * 62),
        replace(evidence, attempt_id=other.attempt_id),
        replace(evidence, incarnation=2),
        replace(evidence, temp_id=other.members[0].temp_id),
        replace(evidence, disposition_id="other"),
    ):
        with pytest.raises(PayloadLedgerError):
            effects.cleanup_temp(scope, wrong, local=local)
    assert own.read_bytes() == b"own"
    with pytest.raises(PayloadBindingError):
        effects.cleanup_temp(scope, evidence)
    assert own.read_bytes() == b"own"
    original = os.unlink

    def checked_unlink(name: str, *, dir_fd: int) -> None:
        require_no_active_transaction(scope.db.engine)
        assert os.path.samestat(os.fstat(dir_fd), own.parent.stat())
        assert name == own.name
        original(name, dir_fd=dir_fd)

    with patch.object(os, "unlink", side_effect=checked_unlink):
        assert effects.cleanup_temp(scope, evidence, local=local) is effects.TempResult.REMOVED
        assert effects.cleanup_temp(scope, evidence, local=local) is effects.TempResult.UNOBSERVED
        with scope.transaction() as conn:
            reap_on(conn, scope.binding, attempt_id=pending.attempt_id)
        own.write_bytes(b"late")
        assert effects.cleanup_temp(scope, evidence, local=local) is effects.TempResult.REMOVED
    assert not own.exists()
    assert peer.read_bytes() == b"peer"
    assert canonical.read_bytes() == b"bytes"
    own.symlink_to(peer)
    with pytest.raises(IntegrityError):
        effects.cleanup_temp(scope, evidence, local=local)
    assert own.is_symlink()
    assert peer.read_bytes() == b"peer"


def test_wrong_or_expired_scope_preserves_temps(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        binding = provision_payload_root(db, tmp_path / "root")
        with writer(db, binding) as active:
            pending, _ = _attempts(active)
            evidence = _temp(active, pending)
            path = binding.root / _SHA[:2] / f".{_SHA}.{evidence.temp_id}.tmp"
            path.parent.mkdir(mode=0o700)
            path.write_bytes(b"retain")
            with active.transaction() as conn:
                abort_on(conn, binding, pending, disposition_id="abort")
            with pytest.raises(PayloadLedgerError):
                effects.cleanup_temp(active, evidence)
        with purge(db, binding) as expired:
            pass
        with pytest.raises(PayloadLedgerError):
            effects.cleanup_temp(expired, evidence)
        assert path.read_bytes() == b"retain"


def test_local_executor_id_binds_exact_process_and_issuance() -> None:
    def derive(
        *,
        machine_id: str = "a" * 32,
        boot_id: str = "b" * 32,
        pid_namespace: int = 1234,
        pid: int = 987,
        start_ticks: int = 4567,
        nonce: str = "c" * 32,
    ) -> str:
        return effects.local_executor_id(
            machine_id=machine_id, boot_id=boot_id, pid_namespace=pid_namespace, pid=pid, start_ticks=start_ticks, nonce=nonce
        )

    identity = derive()
    assert identity == derive(boot_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    assert identity.startswith("local-" + "c" * 32 + "-")
    assert len(identity) <= 128
    assert "a" * 32 not in identity and "b" * 32 not in identity
    assert identity != derive(machine_id="d" * 32)
    assert identity != derive(boot_id="d" * 32)
    assert identity != derive(pid_namespace=2222)
    assert identity != derive(pid=988)
    assert identity != derive(start_ticks=4568)
    assert identity != derive(nonce="d" * 32)
    with pytest.raises(PayloadLedgerError):
        derive(boot_id="bad")
    with pytest.raises(PayloadLedgerError):
        derive(machine_id="0" * 32)
    with pytest.raises(PayloadLedgerError):
        derive(pid_namespace=0)
    with pytest.raises(PayloadLedgerError):
        derive(pid=True)
    with pytest.raises(PayloadLedgerError):
        derive(start_ticks=-1)
    with pytest.raises(PayloadLedgerError):
        derive(nonce="")


def test_reconstructed_issuance_never_authorizes_unlink(scope: ArbitrationScope, canonical: Path) -> None:
    issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
    member = issuance.PurgeMember("work", _SHA, 1)
    reservation = issuance.Reservation(issuer.epoch, member, PayloadReservationOrigin.ACTIVE, "receipt", 0)
    fake = issuance.Issuance(reservation, "unrecorded", datetime.now(UTC))
    with patch.object(os, "unlink", side_effect=AssertionError("no authority")), pytest.raises(PayloadLedgerError):
        issuer.dispatch(fake)
    issuer.join()
    with pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(fake)
    assert canonical.read_bytes() == b"bytes"


def test_unqualified_local_cannot_dispatch(scope: ArbitrationScope, canonical: Path) -> None:
    issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch")
    reservation = _prior_reservation(scope.db, scope.binding, issuer.epoch, sha256=_SHA)
    permit = issuer.issue(reservation, issuance_id="first")
    with pytest.raises(PayloadBindingError):
        issuer.dispatch(permit)
    assert canonical.read_bytes() == b"bytes"
    issuer.join()
    issuer.certify_unsent(permit).require_unsent()


def test_nomination_requires_fresh_recount_and_permit(scope: ArbitrationScope, canonical: Path) -> None:
    (candidate,) = effects.nominate(scope.binding)
    assert isinstance(candidate, effects.CanonicalNomination)
    issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
    reservation = reserve_for_test(scope.db, scope.binding, issuer.epoch, sha256=candidate.sha256, receipt="verified")
    assert canonical.read_bytes() == b"bytes"
    permit = issuer.issue(reservation, issuance_id="first")
    assert canonical.read_bytes() == b"bytes"
    outcome = issuer.dispatch(permit)
    _settle(scope, outcome)
    _close(scope, issuer.join())
    assert _states(scope, permit) == (PayloadPermitState.REMOVED, PayloadDigestState.DELETED)
    assert not canonical.exists()


def test_pending_created_after_nomination_wins_recount(scope: ArbitrationScope, canonical: Path) -> None:
    (candidate,) = effects.nominate(scope.binding)
    assert isinstance(candidate, effects.CanonicalNomination)
    issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
    pending, _ = _attempts(scope)
    member = issuance.PurgeMember("work", candidate.sha256, pending.members[0].incarnation)
    with scope.transaction() as conn:
        _plan(conn, scope.binding, member)
    with scope.transaction() as conn, pytest.raises(PayloadProtectionError):
        issuance.reserve_on(conn, scope.binding, issuer.epoch, member, planner_id="planner", revision=1)
    with scope.db.read_only_connection() as conn:
        assert conn.execute(select(permits)).first() is None
        assert conn.execute(select(digests.c.state)).scalar_one() == PayloadDigestState.ACTIVE
    assert canonical.read_bytes() == b"bytes"


@pytest.mark.parametrize("fault", ["scope", "mount", "filesystem", "device", "root_inode"])
def test_explicit_qualification_binds_current_root_and_scope(scope: ArbitrationScope, canonical: Path, fault: str) -> None:
    local = _local(scope)
    mount = local.mount
    wrong = {
        "scope": replace(local, scope=replace(scope)),
        "mount": replace(local, mount=replace(mount, mount_id=mount.mount_id + 1)),
        "filesystem": replace(local, mount=replace(mount, filesystem="nfs4")),
        "device": replace(local, mount=replace(mount, device=mount.device + 1)),
        "root_inode": replace(local, mount=replace(mount, root_inode=mount.root_inode + 1)),
    }
    issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=wrong[fault])
    reservation = _prior_reservation(scope.db, scope.binding, issuer.epoch, sha256=_SHA)
    permit = issuer.issue(reservation, issuance_id="first")
    with patch.object(os, "unlink", side_effect=AssertionError("stale qualification")), pytest.raises(PayloadBindingError):
        issuer.dispatch(permit)
    assert canonical.read_bytes() == b"bytes"
    issuer.join()
    issuer.certify_unsent(permit).require_unsent()


def test_temp_sync_error_is_not_absence(scope: ArbitrationScope, canonical: Path) -> None:
    local = _local(scope)
    pending, _ = _attempts(scope)
    evidence = _temp(scope, pending)
    own = canonical.with_name(f".{_SHA}.{evidence.temp_id}.tmp")
    own.write_bytes(b"own")
    with scope.transaction() as conn:
        abort_on(conn, scope.binding, pending, disposition_id="abort")
    with patch.object(os, "fsync", side_effect=FileNotFoundError(errno.ENOENT, "sync")), pytest.raises(FileNotFoundError):
        effects.cleanup_temp(scope, evidence, local=local)
    assert not own.exists()


def _issue(scope: ArbitrationScope, *, shared: bool = False) -> tuple[effects.PayloadIssuer, issuance.Issuance]:
    storage = effects.StorageProfile.SHARED if shared else effects.StorageProfile.LOCAL
    issuer = effects.PayloadIssuer(scope, storage=storage, epoch_id="epoch", local=None if shared else _local(scope))
    reservation = _prior_reservation(scope.db, scope.binding, issuer.epoch, sha256=_SHA)
    return issuer, issuer.issue(reservation, issuance_id="first")


def _states(scope: ArbitrationScope, permit: issuance.Issuance) -> tuple[str, str]:
    with scope.db.read_only_connection() as conn:
        return (
            conn.execute(select(permits.c.state).where(permits.c.issuance_id == permit.issuance_id)).scalar_one(),
            conn.execute(select(digests.c.state).where(digests.c.sha256 == _SHA)).scalar_one(),
        )


def _settle(scope: ArbitrationScope, outcome: effects.DefinitiveOutcome) -> None:
    with durable_transaction(
        scope.db,
        transaction=scope.transaction,
        confirm=lambda conn: issuance.confirm_disposition_on(conn, outcome.issuance, state=outcome.state, disposition_id="settled"),
    ) as conn:
        issuance.settle_on(conn, scope.binding, outcome, disposition_id="settled")


def _close(scope: ArbitrationScope, joined: effects.JoinedIssuer) -> None:
    with durable_transaction(
        scope.db,
        transaction=scope.transaction,
        confirm=lambda conn: issuance.confirm_close_on(conn, joined.epoch, close_id="closed"),
    ) as conn:
        issuance.close_epoch_on(conn, scope.binding, joined, close_id="closed")


def test_original_executor_dispatches_once_after_commit(scope: ArbitrationScope, canonical: Path) -> None:
    issuer, permit = _issue(scope)
    assert _states(scope, permit) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
    assert issuer.epoch == permit.reservation.epoch
    assert issuer.epoch.storage == "local"
    assert issuer.epoch.executor_id.startswith("local-")
    other = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="second")
    assert other.epoch.executor_id != issuer.epoch.executor_id
    with pytest.raises(PayloadLedgerError):
        other.dispatch(permit)
    with pytest.raises(PayloadLedgerError):
        copy(issuer).dispatch(permit)
    with pytest.raises(PayloadLedgerError):
        issuer.dispatch(replace(permit))
    with patch.object(os, "getpid", return_value=os.getpid() + 1), pytest.raises(PayloadLedgerError):
        issuer.dispatch(permit)
    with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(PayloadLedgerError):
        pool.submit(issuer.dispatch, permit).result()
    with scope.transaction(), pytest.raises(NestedAcquisitionError):
        issuer.dispatch(permit)
    with pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(permit)
    assert canonical.read_bytes() == b"bytes"

    original_unlink = os.unlink
    original_sync = os.fsync
    calls: list[str] = []

    def unlink(name: str, *, dir_fd: int) -> None:
        assert name == canonical.name and os.path.samestat(os.fstat(dir_fd), canonical.parent.stat())
        require_no_active_transaction(scope.db.engine)
        with scope.db.read_only_connection() as conn:
            assert issuance.confirm_issuance_on(conn, permit)
        with pytest.raises(PayloadLedgerError):
            issuer.join()
        with pytest.raises(PayloadLedgerError):
            issuer.dispatch(permit)
        calls.append("unlink")
        original_unlink(name, dir_fd=dir_fd)

    def sync(fd: int) -> None:
        require_no_active_transaction(scope.db.engine)
        assert os.path.samestat(os.fstat(fd), canonical.parent.stat())
        calls.append("sync")
        original_sync(fd)

    with patch.object(os, "unlink", side_effect=unlink), patch.object(os, "fsync", side_effect=sync):
        outcome = issuer.dispatch(permit)
        with pytest.raises(PayloadLedgerError):
            issuer.dispatch(permit)
    assert calls == ["unlink", "sync"]
    assert not canonical.exists()
    assert outcome.issuance is permit
    assert outcome.state is PayloadPermitState.REMOVED
    assert (outcome.physical_removals, outcome.removed_bytes, outcome.errno) == (1, 5, None)
    outcome.require_definitive()
    with pytest.raises(PayloadLedgerError):
        replace(outcome).require_definitive()
    with pytest.raises(PayloadLedgerError):
        replace(outcome, state=PayloadPermitState.FAILED).require_definitive()
    joined = issuer.join()
    with pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(permit)
    with pytest.raises(PayloadLedgerError):
        replace(joined).require_joined()
    _settle(scope, outcome)
    _close(scope, joined)
    assert _states(scope, permit) == (PayloadPermitState.REMOVED, PayloadDigestState.DELETED)


def test_old_issuer_stops_after_verified_transfer(scope: ArbitrationScope, canonical: Path) -> None:
    # Synthetic exit and drain verification advance the real ledger as if a
    # process had stopped. Retain its object solely to check stale dispatch.
    with patch.object(effects, "_current_local_executor", return_value=_local_identity()):
        old, permit = _issue(scope)
    successor = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="next", local=_local(scope))
    proof = issuance.D17Proof(_death(old.epoch), issuance.VerifiedRequestDrain(permit, "kernel", "exit", "drain"), "resolved")
    with durable_transaction(
        scope.db,
        transaction=scope.transaction,
        confirm=lambda conn: (
            issuance.confirm_reservation_on(conn, moved)
            and issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.RESOLVED, disposition_id="resolved")
        ),
    ) as conn:
        moved = issuance.transfer_on(conn, scope.binding, permit.reservation, successor.epoch, proof=proof)
    assert _states(scope, permit) == (PayloadPermitState.RESOLVED, PayloadDigestState.DELETING)
    with pytest.raises(PayloadLedgerError):
        old.dispatch(permit)
    old.join()
    with pytest.raises(PayloadLedgerError):
        old.certify_unsent(permit)
    assert canonical.read_bytes() == b"bytes"
    second = successor.issue(moved, issuance_id="second")
    _settle(scope, successor.dispatch(second))
    _close(scope, successor.join())
    assert _states(scope, second) == (PayloadPermitState.REMOVED, PayloadDigestState.DELETED)
    assert not canonical.exists()


@pytest.mark.parametrize("quarantine", [False, True])
def test_lost_confirmation_never_dispatches_raw_permit(scope: ArbitrationScope, canonical: Path, quarantine: bool) -> None:
    issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
    reservation = _prior_reservation(scope.db, scope.binding, issuer.epoch, sha256=_SHA)
    seen: list[issuance.Issuance] = []
    original = issuance.confirm_issuance_on

    def unavailable(conn: Connection, permit: issuance.Issuance) -> bool:
        assert original(conn, permit)
        seen.append(permit)
        return False

    with patch.object(issuance, "confirm_issuance_on", side_effect=unavailable), pytest.raises(PayloadCommitUnknown):
        issuer.issue(reservation, issuance_id="lost")
    (permit,) = seen
    assert _states(scope, permit) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
    with pytest.raises(PayloadLedgerError):
        issuer.dispatch(permit)
    with pytest.raises(PayloadLedgerError):
        issuer.issue(reservation, issuance_id="new")
    assert issuer.unconfirmed is permit
    if quarantine:
        with scope.transaction() as conn:
            _quarantine(conn, scope.binding, _SHA)
    joined = issuer.join()
    _settle_unsent(scope, joined, issuer.certify_unsent(permit))
    assert _states(scope, permit) == (PayloadPermitState.UNSENT, PayloadDigestState.DELETING)
    assert canonical.read_bytes() == b"bytes"


def _settle_unsent(scope: ArbitrationScope, joined: effects.JoinedIssuer, unsent: effects.CertifiedUnsent) -> None:
    permit = unsent.issuance
    with pytest.raises(PayloadLedgerError):
        replace(unsent).require_unsent()
    with durable_transaction(
        scope.db,
        transaction=scope.transaction,
        confirm=lambda conn: issuance.confirm_disposition_on(conn, permit, state=PayloadPermitState.UNSENT, disposition_id="stopped"),
    ) as conn:
        issuance.certify_unsent_on(conn, scope.binding, unsent, disposition_id="stopped")
    _close(scope, joined)


@pytest.mark.parametrize("quarantine", [False, True])
def test_permit_certified_unsent_only_after_join(scope: ArbitrationScope, canonical: Path, quarantine: bool) -> None:
    issuer, permit = _issue(scope)
    if quarantine:
        with scope.transaction() as conn:
            _quarantine(conn, scope.binding, _SHA)
        with pytest.raises(PayloadCommitUnknown):
            issuer.dispatch(permit)
    with pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(permit)
    joined = issuer.join()
    with pytest.raises(PayloadLedgerError):
        issuer.dispatch(permit)
    with pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(replace(permit))
    _settle_unsent(scope, joined, issuer.certify_unsent(permit))
    assert _states(scope, permit) == (PayloadPermitState.UNSENT, PayloadDigestState.DELETING)
    assert canonical.read_bytes() == b"bytes"


@pytest.mark.parametrize("late", [False, True], ids=["measured-empty", "late-install"])
def test_removal_preserves_unobserved_size_in_audit(scope: ArbitrationScope, late: bool) -> None:
    data = b"late nonempty payload" if late else b""
    key = hashlib.sha256(data).hexdigest()
    target = scope.binding.root / key[:2] / key
    target.parent.mkdir(mode=0o700)
    temp = target.with_name(f".{key}.{uuid4().hex}.tmp")
    installed = temp if late else target
    installed.write_bytes(data)
    assert hashlib.sha256(installed.read_bytes()).hexdigest() == key

    issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
    reservation = _prior_reservation(scope.db, scope.binding, issuer.epoch, sha256=key)
    permit = issuer.issue(reservation, issuance_id="first")
    original = os.unlink

    def remove(name: str, *, dir_fd: int) -> None:
        assert name == key
        if late:
            # An invalidated worker can finish its verified replace after
            # the purger observed a missing name and before the real unlink.
            assert not target.exists()
            os.replace(temp.name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        assert target.read_bytes() == data
        original(name, dir_fd=dir_fd)

    with patch.object(os, "unlink", side_effect=remove) as unlink:
        outcome = issuer.dispatch(permit)
    unlink.assert_called_once()
    assert not target.exists()
    assert outcome.state is PayloadPermitState.REMOVED
    assert outcome.physical_removals == 1
    expected_bytes = None if late else 0
    assert outcome.removed_bytes == expected_bytes
    _settle(scope, outcome)
    with scope.db.read_only_connection() as conn:
        row = conn.execute(
            select(audit_events.c.evidence_json).where(
                audit_events.c.namespace == scope.binding.namespace, audit_events.c.sha256 == key, audit_events.c.operation_id == "settled"
            )
        ).scalar_one()
    evidence = json.loads(row)
    assert evidence["physical_removals"] == 1
    assert evidence["removed_bytes"] == expected_bytes


@pytest.mark.parametrize("missing_shard", [False, True])
def test_absence_requires_real_unlink(scope: ArbitrationScope, missing_shard: bool) -> None:
    if not missing_shard:
        (scope.binding.root / _SHA[:2]).mkdir(mode=0o700)
    issuer, permit = _issue(scope)
    with patch.object(os, "unlink", wraps=os.unlink) as unlink:
        outcome = issuer.dispatch(permit)
    unlink.assert_called_once()
    assert unlink.call_args.args == (_SHA,)
    assert "dir_fd" in unlink.call_args.kwargs
    assert outcome.state is PayloadPermitState.ABSENT
    assert (outcome.physical_removals, outcome.removed_bytes, outcome.errno) == (0, 0, errno.ENOENT)
    _settle(scope, outcome)
    assert _states(scope, permit) == (PayloadPermitState.ABSENT, PayloadDigestState.DELETED)


@pytest.mark.parametrize("retry", [False, True])
def test_definitive_failure_only_retries_with_new_permit(scope: ArbitrationScope, canonical: Path, retry: bool) -> None:
    issuer, first = _issue(scope)
    with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "denied")) as unlink:
        failure = issuer.dispatch(first)
        with pytest.raises(PayloadLedgerError):
            issuer.dispatch(first)
    unlink.assert_called_once()
    assert failure.state is PayloadPermitState.FAILED
    assert (failure.physical_removals, failure.removed_bytes, failure.errno) == (0, 0, errno.EACCES)
    assert _states(scope, first) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
    assert canonical.read_bytes() == b"bytes"
    if retry:
        with pytest.raises(PayloadLedgerError):
            issuer.retry(failure, disposition_id="failed", issuance_id="first")
        assert _states(scope, first) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
        second = issuer.retry(failure, disposition_id="failed", issuance_id="replacement")
        assert _states(scope, first) == (PayloadPermitState.FAILED, PayloadDigestState.DELETING)
        assert _states(scope, second) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
        with pytest.raises(PayloadLedgerError):
            issuer.dispatch(first)
        outcome = issuer.dispatch(second)
        assert not canonical.exists()
        assert outcome.state is PayloadPermitState.REMOVED
        _settle(scope, outcome)
        assert _states(scope, second) == (PayloadPermitState.REMOVED, PayloadDigestState.DELETED)
    else:
        _settle(scope, failure)
        assert _states(scope, first) == (PayloadPermitState.FAILED, PayloadDigestState.DELETING)
    _close(scope, issuer.join())


def test_lost_replacement_confirmation_does_not_inherit_first_dispatch(scope: ArbitrationScope, canonical: Path) -> None:
    issuer, first = _issue(scope)
    with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "denied")):
        failure = issuer.dispatch(first)
    with patch.object(issuance, "confirm_disposition_on", return_value=False), pytest.raises(PayloadCommitUnknown):
        issuer.retry(failure, disposition_id="failed", issuance_id="replacement")
    second = issuer.unconfirmed
    assert second is not None
    assert _states(scope, first) == (PayloadPermitState.FAILED, PayloadDigestState.DELETING)
    assert _states(scope, second) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
    with pytest.raises(PayloadLedgerError):
        issuer.dispatch(second)
    with pytest.raises(PayloadLedgerError):
        issuer.dispatch(first)
    issuer.join()
    with pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(first)
    issuer.certify_unsent(second).require_unsent()
    assert canonical.read_bytes() == b"bytes"


@pytest.mark.parametrize("retry", [False, True])
def test_interrupt_after_permit_commit_preserves_unsent_candidate(scope: ArbitrationScope, canonical: Path, retry: bool) -> None:
    issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
    reservation = _prior_reservation(scope.db, scope.binding, issuer.epoch, sha256=_SHA)
    original = issuance.confirm_issuance_on
    interruption = KeyboardInterrupt("stop")
    observed: list[issuance.Issuance] = []

    def interrupted(conn: Connection, permit: issuance.Issuance) -> bool:
        assert original(conn, permit)
        observed.append(permit)
        raise interruption

    if retry:
        first = issuer.issue(reservation, issuance_id="first")
        with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "denied")):
            failed = issuer.dispatch(first)
    with patch.object(issuance, "confirm_issuance_on", side_effect=interrupted), pytest.raises(KeyboardInterrupt) as caught:
        if retry:
            issuer.retry(failed, disposition_id="failed", issuance_id="next")
        else:
            issuer.issue(reservation, issuance_id="first")
    assert caught.value is interruption
    (permit,) = observed
    assert issuer.unconfirmed is permit
    assert _states(scope, permit) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
    with pytest.raises(PayloadLedgerError):
        issuer.dispatch(permit)
    joined = issuer.join()
    _settle_unsent(scope, joined, issuer.certify_unsent(permit))
    assert _states(scope, permit) == (PayloadPermitState.UNSENT, PayloadDigestState.DELETING)
    assert canonical.read_bytes() == b"bytes"


def test_deadline_spent_during_profile_check_prevents_shard_creation(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "root")
    original = effects._require_local

    def consume(active: ArbitrationScope, fd: int, qualification: effects.LocalQualification | None) -> None:
        original(active, fd, qualification)
        clock.return_value = active.deadline + 1

    with (
        patch.object(effects.arbitration, "monotonic", return_value=10) as clock,
        patch.object(os, "unlink", side_effect=AssertionError("unsent permit")),
    ):
        with arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=20, owner_id="original") as active:
            issuer, permit = _issue(active)
            with patch.object(effects, "_require_local", side_effect=consume), pytest.raises(PayloadDeadlineError):
                issuer.dispatch(permit)
            assert not (binding.root / _SHA[:2]).exists()
            joined = issuer.join()
            with pytest.raises(PayloadDeadlineError):
                issuer.certify_unsent(permit)
        assert clock.return_value == 21
        with arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=30, owner_id="recovery") as recovery:
            with pytest.raises(PayloadLedgerError):
                issuer.dispatch(permit)
            with pytest.raises(PayloadLedgerError):
                issuer.issue(permit.reservation, issuance_id="new")
            with pytest.raises(PayloadLedgerError):
                issuer.certify_unsent(permit, disposition_scope=active)
            _settle_unsent(recovery, joined, issuer.certify_unsent(permit, disposition_scope=recovery))
            assert _states(recovery, permit) == (PayloadPermitState.UNSENT, PayloadDigestState.DELETING)
            assert not (binding.root / _SHA[:2]).exists()


@pytest.mark.parametrize("phase", ["issue", "unknown-issue", "retry", "unknown-retry", "dispatch"])
def test_expired_confirmation_releases_only_the_unsent_request(ledger_db: LandscapeDB, tmp_path: Path, phase: str) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "root")
    original = issuance.confirm_issuance_on

    def expire(conn: Connection, permit: issuance.Issuance) -> bool:
        assert original(conn, permit)
        clock.return_value = 21
        return not phase.startswith("unknown")

    with patch.object(effects.arbitration, "monotonic", return_value=10) as clock:
        with arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=20, owner_id="first") as active:
            issuer = effects.PayloadIssuer(active, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(active))
            reservation = _prior_reservation(ledger_db, binding, issuer.epoch, sha256=_SHA)
            if phase.endswith("issue"):
                with patch.object(issuance, "confirm_issuance_on", side_effect=expire):
                    if phase == "issue":
                        permit = issuer.issue(reservation, issuance_id="first")
                    else:
                        with pytest.raises(PayloadCommitUnknown):
                            issuer.issue(reservation, issuance_id="first")
                        assert issuer.unconfirmed is not None
                        permit = issuer.unconfirmed
            elif phase.endswith("retry"):
                first = issuer.issue(reservation, issuance_id="first")
                with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "denied")):
                    failed = issuer.dispatch(first)
                with patch.object(issuance, "confirm_issuance_on", side_effect=expire):
                    if phase == "retry":
                        permit = issuer.retry(failed, disposition_id="failed", issuance_id="next")
                    else:
                        with pytest.raises(PayloadCommitUnknown):
                            issuer.retry(failed, disposition_id="failed", issuance_id="next")
                        assert issuer.unconfirmed is not None
                        permit = issuer.unconfirmed
                assert _states(active, first) == (PayloadPermitState.FAILED, PayloadDigestState.DELETING)
            else:
                permit = issuer.issue(reservation, issuance_id="first")
                with patch.object(issuance, "confirm_issuance_on", side_effect=expire), pytest.raises(PayloadDeadlineError):
                    issuer.dispatch(permit)
            assert clock.return_value == 21
            with pytest.raises(PayloadDeadlineError):
                issuer.dispatch(permit)

        # The executor can permanently stop even after the effect scope exits.
        joined = issuer.join()
        with arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=30, owner_id="last") as recovery:
            with pytest.raises(PayloadLedgerError):
                issuer.dispatch(permit)
            _settle_unsent(recovery, joined, issuer.certify_unsent(permit, disposition_scope=recovery))
            assert _states(recovery, permit) == (PayloadPermitState.UNSENT, PayloadDigestState.DELETING)


def test_fresh_disposition_requires_the_exact_active_authority(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "root")
    with purge(ledger_db, binding) as active:
        issuer, permit = _issue(active)
    joined = issuer.join()
    with writer(ledger_db, binding) as shared, pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(permit, disposition_scope=shared)
    with (
        LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as other,
        purge(other, binding) as other_engine,
        pytest.raises(PayloadLedgerError),
    ):
        issuer.certify_unsent(permit, disposition_scope=other_engine)
    alias = replace(binding, root=binding.root / ".." / binding.root.name)
    with purge(ledger_db, alias) as other_binding, pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(permit, disposition_scope=other_binding)
    with purge(ledger_db, binding) as recovery:
        with patch.object(os, "getpid", return_value=os.getpid() + 1), pytest.raises(PayloadLedgerError):
            issuer.certify_unsent(permit, disposition_scope=recovery)
        with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(PayloadLedgerError):
            pool.submit(issuer.certify_unsent, permit, disposition_scope=recovery).result()
        with pytest.raises(PayloadLedgerError):
            issuer.certify_unsent(replace(permit), disposition_scope=recovery)
        with pytest.raises(PayloadLedgerError):
            issuer.dispatch(permit)
        _settle_unsent(recovery, joined, issuer.certify_unsent(permit, disposition_scope=recovery))
        assert _states(recovery, permit) == (PayloadPermitState.UNSENT, PayloadDigestState.DELETING)


def test_pending_readback_can_expire_without_losing_unsent_evidence(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "root")
    with purge(ledger_db, binding) as active:
        issuer, permit = _issue(active)
    joined = issuer.join()
    original = issuance.confirm_pending_on

    def expire(conn: Connection, candidate: issuance.Issuance) -> bool:
        assert original(conn, candidate)
        clock.return_value = 21
        return True

    with patch.object(effects.arbitration, "monotonic", return_value=10) as clock:
        with (
            arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=20, owner_id="short") as first,
            patch.object(issuance, "confirm_pending_on", side_effect=expire),
            pytest.raises(PayloadDeadlineError),
        ):
            issuer.certify_unsent(permit, disposition_scope=first)
        with arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=30, owner_id="last") as recovery:
            assert _states(recovery, permit) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
            _settle_unsent(recovery, joined, issuer.certify_unsent(permit, disposition_scope=recovery))
            assert _states(recovery, permit) == (PayloadPermitState.UNSENT, PayloadDigestState.DELETING)


def test_interruption_of_unlink_is_never_unsent(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "root")
    target = binding.root / _SHA[:2] / _SHA
    target.parent.mkdir(mode=0o700)
    target.write_bytes(b"bytes")
    original = os.unlink
    interruption = KeyboardInterrupt("during unlink")

    def interrupted(name: str, *, dir_fd: int) -> None:
        original(name, dir_fd=dir_fd)
        raise interruption

    with purge(ledger_db, binding) as active:
        issuer, permit = _issue(active)
        with patch.object(os, "unlink", side_effect=interrupted), pytest.raises(KeyboardInterrupt) as caught:
            issuer.dispatch(permit)
        assert caught.value is interruption
    joined = issuer.join()
    assert not target.exists()
    with purge(ledger_db, binding) as recovery:
        with pytest.raises(PayloadLedgerError):
            issuer.certify_unsent(permit, disposition_scope=recovery)
        with pytest.raises(PayloadLedgerError):
            issuer.dispatch(permit)
        with pytest.raises(PayloadLedgerError):
            _close(recovery, joined)
        assert _states(recovery, permit) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)


def test_expiry_after_unlink_allows_settlement_only(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "root")
    target = binding.root / _SHA[:2] / _SHA
    target.parent.mkdir(mode=0o700)
    target.write_bytes(b"bytes")
    original = os.unlink

    def expire(name: str, *, dir_fd: int) -> None:
        original(name, dir_fd=dir_fd)
        clock.return_value = 21

    with patch.object(effects.arbitration, "monotonic", return_value=10) as clock, patch.object(os, "unlink", side_effect=expire) as unlink:
        with arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=20, owner_id="first") as active:
            issuer, permit = _issue(active)
            outcome = issuer.dispatch(permit)
            joined = issuer.join()
        assert not target.exists()
        assert outcome.state is PayloadPermitState.REMOVED
        with arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=30, owner_id="last") as recovery:
            with pytest.raises(PayloadLedgerError):
                issuer.certify_unsent(permit, disposition_scope=recovery)
            with pytest.raises(PayloadLedgerError):
                issuer.dispatch(permit)
            _settle(recovery, outcome)
            _close(recovery, joined)
            assert _states(recovery, permit) == (PayloadPermitState.REMOVED, PayloadDigestState.DELETED)
        unlink.assert_called_once()


@pytest.mark.parametrize("point", ["unknown-request", "after-unlink", "sync"])
def test_uncertain_effect_retains_issuing(scope: ArbitrationScope, canonical: Path, point: str) -> None:
    issuer, permit = _issue(scope)
    original = os.unlink

    def fail_after(name: str, *, dir_fd: int) -> None:
        if point == "after-unlink":
            original(name, dir_fd=dir_fd)
        raise OSError(errno.EIO, "outcome unknown")

    fault = (
        patch.object(os, "fsync", side_effect=OSError(errno.EIO, "sync"))
        if point == "sync"
        else patch.object(os, "unlink", side_effect=fail_after)
    )
    with fault, pytest.raises(effects.EffectUnresolved) as err:
        issuer.dispatch(permit)
    assert err.value.issuance is permit
    assert canonical.exists() is (point == "unknown-request")
    with pytest.raises(PayloadLedgerError):
        issuer.dispatch(permit)
    joined = issuer.join()
    with pytest.raises(PayloadLedgerError):
        issuer.certify_unsent(permit)
    with pytest.raises(PayloadLedgerError):
        _close(scope, joined)
    assert _states(scope, permit) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)


def test_shared_requires_qualification_before_dispatch(scope: ArbitrationScope, canonical: Path) -> None:
    issuer, permit = _issue(scope, shared=True)
    with patch.object(os, "unlink", side_effect=AssertionError("unqualified storage")), pytest.raises(PayloadBindingError):
        issuer.dispatch(permit)
    assert canonical.read_bytes() == b"bytes"
    issuer.join()
    issuer.certify_unsent(permit).require_unsent()


@pytest.mark.parametrize("proof", ["drained", "outstanding", "foreign", "wrong-result", "unsynced"])
def test_shared_acknowledgement_bound_to_all_requests(scope: ArbitrationScope, canonical: Path, proof: str) -> None:
    issuer, permit = _issue(scope, shared=True)
    assert issuer.epoch.storage == "shared"

    def verify(actual: issuance.Issuance, error: int | None) -> effects._SharedDisposition:
        assert actual is permit
        assert error == (None if proof == "unsynced" else errno.ENOENT)
        return effects._SharedDisposition(
            issuance=replace(permit, issuance_id="other") if proof == "foreign" else permit,
            errno=errno.EACCES if proof == "wrong-result" else error,
            requests_drained=proof != "outstanding",
            removal_durable=proof != "unsynced",
        )

    # A definitive shared ENOENT is possible even with a visible cached name.
    with patch.object(effects, "_shared_verifier", return_value=verify):
        if proof == "unsynced":
            with pytest.raises(effects.EffectUnresolved):
                issuer.dispatch(permit)
            assert not canonical.exists()
        else:
            with patch.object(os, "unlink", side_effect=FileNotFoundError(errno.ENOENT, "no entry")) as unlink:
                if proof == "drained":
                    outcome = issuer.dispatch(permit)
                    assert outcome.state is PayloadPermitState.LOGICAL
                    assert (outcome.physical_removals, outcome.removed_bytes, outcome.errno) == (0, 0, errno.ENOENT)
                    _settle(scope, outcome)
                    assert _states(scope, permit) == (PayloadPermitState.LOGICAL, PayloadDigestState.DELETED)
                    with scope.db.read_only_connection() as conn:
                        row = conn.execute(select(nominations)).one()
                        assert (row.issuance_id, row.namespace, row.sha256, row.incarnation, row.reconciled_at) == (
                            permit.issuance_id,
                            scope.binding.namespace,
                            _SHA,
                            permit.reservation.member.incarnation,
                            None,
                        )
                else:
                    with pytest.raises(effects.EffectUnresolved):
                        issuer.dispatch(permit)
            unlink.assert_called_once()
            assert canonical.read_bytes() == b"bytes"
    if proof != "drained":
        assert _states(scope, permit) == (PayloadPermitState.ISSUING, PayloadDigestState.DELETING)
        issuer.join()
        with pytest.raises(PayloadLedgerError):
            issuer.certify_unsent(permit)


@pytest.mark.parametrize("fault", ["shard", "mount", "root", "name", "hardlink"])
def test_wrong_or_aliased_target_refused_before_dispatch(scope: ArbitrationScope, canonical: Path, tmp_path: Path, fault: str) -> None:
    issuer, permit = _issue(scope)
    saved = tmp_path / "saved"
    reference = canonical
    if fault == "shard":
        canonical.parent.rename(saved)
        canonical.parent.symlink_to(saved, target_is_directory=True)
    elif fault == "root":
        scope.binding.root.rename(saved)
        scope.binding.root.mkdir(mode=0o700)
        reference = saved / _SHA[:2] / _SHA
    elif fault == "name":
        canonical.rename(saved)
        canonical.symlink_to(saved)
    elif fault == "hardlink":
        saved.hardlink_to(canonical)
    original = effects._mount_id

    def mount(fd: int) -> int:
        if fault == "mount" and os.path.samestat(os.fstat(fd), canonical.parent.stat()):
            return -1
        return original(fd)

    with (
        patch.object(effects, "_mount_id", side_effect=mount),
        patch.object(os, "unlink", side_effect=AssertionError("wrong target")),
        pytest.raises((PayloadBindingError, IntegrityError)),
    ):
        issuer.dispatch(permit)
    assert reference.read_bytes() == b"bytes"
    issuer.join()
    issuer.certify_unsent(permit).require_unsent()
