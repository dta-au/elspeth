"""Orphan reconciliation on disposable, explicitly qualified local payload roots."""

from __future__ import annotations

import errno
import os
from collections.abc import Generator, Iterator
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_identity import PayloadAttemptError, PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import closure, effects, executor, files, issuance, reconciliation
from elspeth.core.payload_ledger.attempts import abort_on, reap_on, seal_on
from elspeth.core.payload_ledger.authority import retire_staging_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.grants import ShareGrants
from elspeth.core.payload_ledger.protection import PayloadProtectionError, has_live_sources_on
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root
from elspeth.core.payload_ledger.retirement import retire_on, retirement_page_on
from tests.unit.core.payload_ledger.test_arbitration import purge
from tests.unit.core.payload_ledger.test_closure import _drive, _start
from tests.unit.core.payload_ledger.test_effects import _local
from tests.unit.core.payload_ledger.test_executor import _approval, _connected, _cutoff, _file, _orphan, _policy, _reconcile
from tests.unit.core.payload_ledger.test_files import DATA, KEY, _Root, _temp, _verify
from tests.unit.core.payload_ledger.test_grants import _issue
from tests.unit.core.payload_ledger.test_retirement import _terminal_token
from tests.unit.core.payload_ledger.test_store import _store


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@pytest.fixture
def root(ledger_db: LandscapeDB, tmp_path: Path) -> _Root:
    store = _store(ledger_db, tmp_path)
    return _Root(ledger_db, store.binding, store.authority)


def _scan(
    db: LandscapeDB,
    binding: PayloadBinding,
    *,
    policy: executor.PurgePolicy | None = None,
    stop: Event | None = None,
) -> reconciliation.ReconciliationScan:
    return reconciliation.ReconciliationScan(
        db,
        binding,
        qualification=_approval(db, binding),
        cutoff=_cutoff(db),
        actor_id="operator",
        policy=_policy() if policy is None else policy,
        stop=stop,
    )


def _step(root: _Root) -> reconciliation.ReconciliationProgress:
    with _scan(root.db, root.binding) as scan:
        return scan.step()


def _assert_state(root: _Root, state: str, incarnation: int, *, held: bool) -> None:
    with root.db.connection() as conn:
        row = conn.execute(select(digests).where(digests.c.sha256 == KEY)).one()
        assert (row.state, row.incarnation, row.protection_hint) == (state, incarnation, int(held))
        assert has_live_sources_on(conn, root.binding, (KEY,)) is held
        if not held:
            assert row.byte_receipt is None


class ReconciliationCases:
    def test_pending_after_enumeration_precedes_recount(self, root: _Root) -> None:
        root.plant()
        contents = effects.nominate

        def claim_after_listing(binding: PayloadBinding) -> Generator[effects.CanonicalNomination | effects.UnattributedName]:
            yield from contents(binding)
            assert root.claim().members[0].sha256 == KEY

        with patch.object(effects, "nominate", side_effect=claim_after_listing):
            result = _step(root)
        assert result.ledger.nominated == (KEY,) and result.ledger.withdrawn
        assert not result.ledger.dispositions and root.path.read_bytes() == DATA
        _assert_state(root, "ACTIVE", 1, held=True)
        with root.db.connection() as conn:
            assert conn.scalar(select(attempts.c.state)) == "PENDING"
            assert conn.execute(select(reservations)).first() is None
            assert conn.execute(select(permits)).first() is None

    def test_stale_positive_and_negative_listings(self, root: _Root) -> None:
        root.plant()
        contents = effects.nominate
        late = b"newly installed"

        def stale(binding: PayloadBinding) -> Generator[effects.CanonicalNomination | effects.UnattributedName]:
            yield from contents(binding)
            root.path.unlink()
            _orphan(binding, late)

        with patch.object(effects, "nominate", side_effect=stale):
            result = _step(root)
        assert result.ledger.nominated == (KEY,) and result.ledger.closed
        assert result.ledger.physical_removals == 0 and result.ledger.removed_bytes == 0
        (absent,) = result.ledger.dispositions
        assert absent.state == "ABSENT" and absent.issuance.reservation.origin == "ABSENT"
        _assert_state(root, "DELETED", 1, held=False)
        (discovered,) = effects.nominate(root.binding)
        assert isinstance(discovered, effects.CanonicalNomination)
        assert _file(root.binding, discovered.sha256).read_bytes() == late
        result = _step(root)
        assert result.ledger.physical_removals == 1 and result.ledger.removed_bytes == len(late)
        assert not _file(root.binding, discovered.sha256).exists()

    def test_restart_recovers_committed_work_without_a_second_listing(self, root: _Root) -> None:
        root.plant()
        with _scan(root.db, root.binding, policy=replace(_policy(), max_pages=1)) as first:
            pending = first.step()
        (plan,) = pending.ledger.pending
        assert pending.more and root.path.read_bytes() == DATA
        with pytest.raises(PayloadLedgerError, match="scan is closed"):
            first.step()
        with patch.object(effects, "nominate", return_value=(entry for entry in ())):
            recovered = _step(root)
        assert not recovered.ledger.nominated and recovered.ledger.closed
        assert recovered.ledger.physical_removals == 1 and not root.path.exists()
        (receipt,) = recovered.ledger.dispositions
        assert receipt.issuance.reservation.member.work_id == plan.work_id
        assert receipt.state == "REMOVED"

    @pytest.mark.parametrize("freeze", [False, True], ids=["connected-seal", "partial-admission"])
    def test_recount_respects_connected_holds_and_exact_freezes(self, ledger_db: LandscapeDB, tmp_path: Path, freeze: bool) -> None:
        db = ledger_db
        binding, keys, cutoff = _connected(db, tmp_path)
        with db.write_connection() as conn:
            candidates = retirement_page_on(conn, binding, cutoff=cutoff)
        assert tuple(candidate.sha256 for candidate in candidates) == keys
        for index, candidate in enumerate(candidates):
            with (
                _terminal_token(db, candidate) as token,
                fenced_leader_transaction(db.engine, token=token, window_seconds=80, verb="retire") as conn,
            ):
                retire_on(conn, binding, candidate, token=token, actor_id="operator", retirement_id=f"retired-{index}")

        if freeze:
            plan = _drive(db, binding, _start(db, binding, keys[0]))
            with db.write_connection() as conn:
                epoch = issuance.open_epoch_on(conn, binding, epoch_id="partial", executor_id="owner", storage="local")
                plan, reserved = closure.admit_page_on(conn, binding, plan, epoch=epoch, limit=1)
            assert plan.state == "APPROVED" and len(reserved) == 1
            assert reserved[0].member.sha256 == keys[0]
        else:
            other = _store(db, tmp_path)
            assert other.binding == binding
            hold = other.adopt(keys[0], deadline=monotonic() + 10)
            assert hold.members[0].sha256 == keys[0]

        with db.connection() as conn:
            assert has_live_sources_on(conn, binding, (keys[0],)) is (not freeze)
            assert not has_live_sources_on(conn, binding, keys[1:])
            before = conn.execute(select(digests).order_by(digests.c.sha256)).all()
            assert all(row.state == "ACTIVE" and row.protection_hint == 0 for row in before[1:])
            existing = conn.execute(select(reservations)).all()
        content = {key: _file(binding, key).read_bytes() for key in keys}
        with _scan(db, binding) as scan, patch.object(os, "unlink", side_effect=AssertionError("protected component")):
            result = scan.step()
        assert result.ledger.nominated == keys
        assert not result.ledger.retirements and not result.ledger.dispositions
        assert content == {key: _file(binding, key).read_bytes() for key in keys}
        with db.connection() as conn:
            assert conn.execute(select(digests).order_by(digests.c.sha256)).all() == before
            assert conn.execute(select(reservations)).all() == existing
            assert conn.execute(select(permits)).first() is None
            if freeze:
                assert result.ledger.occupied == keys
                assert conn.execute(select(work.c.kind, work.c.state)).one() == ("PURGE", "APPROVED")
            else:
                assert not result.ledger.occupied
                assert conn.execute(select(work.c.member_count, work.c.state)).all() == [(len(keys), "WITHDRAWN")] * len(keys)

    def test_closed_share_preserves_pins_and_obligations(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        parent = provision_payload_root(ledger_db, tmp_path / "payload")
        service = ShareGrants(ledger_db, provision_share_root(ledger_db, parent))
        grant = _issue(service)
        key = grant.grant_hash
        original = _file(service.binding, key).read_bytes()
        with service.hold(grant, owner_id="reader") as reader:
            service.close(grant)
            with ledger_db.connection() as conn:
                assert (
                    conn.scalar(select(pin_members.c.pin_id).where(pin_members.c.sha256 == key, pin_members.c.released_at.is_(None)))
                    == reader.pin_id
                )
                assert conn.scalar(
                    select(obligations.c.publication_id).where(obligations.c.sha256 == key, obligations.c.retirement_id.is_(None))
                )
            with _scan(ledger_db, service.binding) as scan:
                result = scan.step()
            assert key in result.ledger.nominated and result.ledger.withdrawn
            assert not result.ledger.retirements and not result.ledger.dispositions
            assert _file(service.binding, key).read_bytes() == original
        with _scan(ledger_db, service.binding) as scan:
            result = scan.step()
        assert key in result.ledger.nominated and result.ledger.withdrawn
        assert not result.ledger.retirements and not result.ledger.dispositions
        assert _file(service.binding, key).read_bytes() == original
        with ledger_db.connection() as conn:
            assert conn.execute(select(reservations)).first() is None
            assert conn.execute(select(permits)).first() is None

    def test_stop_before_temp_unlink_retains_exact_work(self, root: _Root) -> None:
        ended = root.claim()
        temp = _temp(root, ended)
        temp.parent.mkdir(mode=0o700)
        temp.write_bytes(b"wait")
        with root.db.write_connection() as conn:
            abort_on(conn, root.binding, ended, disposition_id="ended")
        stop = Event()
        target_size = effects._target_size

        def interrupt(fd: int, name: str) -> int | None:
            assert name == temp.name
            stop.set()
            return target_size(fd, name)

        with _scan(root.db, root.binding, stop=stop) as scan:
            with patch.object(effects, "_target_size", side_effect=interrupt):
                paused = scan.step()
            assert paused.stopped and paused.more and not paused.temps
            assert temp.read_bytes() == b"wait"
            stop.clear()
            resumed = scan.step()
        assert not resumed.stopped and not resumed.more
        assert resumed.temps[0][1] is effects.TempResult.REMOVED and not temp.exists()

    @pytest.mark.parametrize("revive_first", [False, True], ids=["reconcile-first", "revive-first"])
    def test_reconcile_late_replace_serializes_with_revival(self, root: _Root, revive_first: bool) -> None:
        root.plant()
        pending = root.claim()
        temp = _temp(root, pending)
        original_replace, original_unlink = os.replace, os.unlink

        def pause_before_replace(src: str, dest: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
            assert (src, dest) == (temp.name, KEY)
            assert temp.read_bytes() == DATA
            with root.db.write_connection() as conn:
                abort_on(conn, root.binding, pending, disposition_id="invalidated")
            # A previously enumerated canonical name is settled while the
            # verified private temp still belongs to the interrupted writer.
            settled = _reconcile(root.db, root.binding, (KEY,))
            assert settled.closed and settled.physical_removals == 1
            _assert_state(root, "DELETED", 1, held=False)
            assert not root.path.exists()
            original_replace(src, dest, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with patch.object(os, "replace", side_effect=pause_before_replace) as install:
            proof = _verify(root, pending)
        install.assert_called_once()
        assert root.path.read_bytes() == DATA
        with root.db.write_connection() as conn, pytest.raises(PayloadAttemptError, match="No complete current payload attempt"):
            seal_on(conn, root.binding, pending, verified=(proof,))

        def before_unlink(name: str, *, dir_fd: int) -> None:
            require_no_active_transaction(root.db.engine)
            assert name == KEY and os.path.samestat(os.fstat(dir_fd), root.path.parent.stat())
            with root.db.connection() as conn:
                assert conn.scalar(select(permits.c.sha256).where(permits.c.state == "ISSUING")) == KEY
                assert conn.scalar(select(reservations.c.origin).where(reservations.c.state == "HELD")) == "DELETED"
            with pytest.raises(PayloadProtectionError, match="frozen for retention"):
                root.claim()
            original_unlink(name, dir_fd=dir_fd)

        if not revive_first:
            with patch.object(os, "unlink", side_effect=before_unlink) as unlink:
                result = _step(root)
            unlink.assert_called_once()
            assert result.ledger.closed and result.ledger.physical_removals == 1
            assert not root.path.exists()
        _assert_state(root, "DELETED", 1, held=False)
        revival = root.claim()
        verified = _verify(root, revival)
        with root.db.write_connection() as conn:
            sealed = seal_on(conn, root.binding, revival, verified=(verified,))
        assert sealed.members[0].incarnation == 2
        _assert_state(root, "ACTIVE", 2, held=True)
        with patch.object(os, "unlink", side_effect=AssertionError("revived payload")):
            observed = _step(root)
        assert observed.ledger.nominated == (KEY,) and observed.ledger.withdrawn
        assert not observed.ledger.dispositions and root.path.read_bytes() == DATA

    def test_corrupt_late_temp_preserves_current_receipt(self, root: _Root) -> None:
        late, current = root.claim(), root.claim()
        proof = _verify(root, current)
        with root.db.write_connection() as conn:
            seal_on(conn, root.binding, current, verified=(proof,))
        temp = _temp(root, late)
        sync = os.fsync

        def damage_after_sync(fd: int) -> None:
            sync(fd)
            if temp.exists() and os.path.samestat(os.fstat(fd), temp.stat()):
                temp.write_bytes(b"corrupt")

        with (
            patch.object(os, "fsync", side_effect=damage_after_sync),
            patch.object(os, "replace", side_effect=AssertionError("unverified temp")),
            pytest.raises(IntegrityError, match="differs from the acquired digest"),
        ):
            _verify(root, late)
        with root.db.write_connection() as conn:
            abort_on(conn, root.binding, late, disposition_id="abort")
        assert temp.read_bytes() == b"corrupt"
        result = _step(root)
        assert result.ledger.withdrawn and not result.ledger.dispositions
        assert result.temps[0][0].attempt_id == late.attempt_id
        assert not temp.exists() and root.path.read_bytes() == DATA
        with root.db.connection() as conn:
            assert conn.scalar(select(digests.c.byte_receipt)) == proof.byte_receipt

    def test_sealed_temp_waits_for_exact_holder_retirement(self, root: _Root) -> None:
        pending = root.claim()
        verified = _verify(root, pending)
        with root.db.write_connection() as conn:
            seal_on(conn, root.binding, pending, verified=(verified,))
        temp = _temp(root, pending)
        temp.write_bytes(DATA)
        assert _step(root).preserved == (effects.UnattributedName(KEY[:2], temp.name),)
        assert temp.read_bytes() == DATA
        with root.db.write_connection() as conn:
            retire_staging_on(conn, root.binding, root.authority, retirement_id="retired")
        ((decision, result),) = _step(root).temps
        assert result is effects.TempResult.REMOVED and not temp.exists()
        assert decision.attempt_id == pending.attempt_id and decision.disposition_id == "retired"

    def test_failed_directory_sync_leaves_an_unheld_active_name(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        root = _Root(ledger_db, store.binding, store.authority)
        original_sync = os.fsync

        def fail_installed_shard(fd: int) -> None:
            if root.path.exists() and os.path.samestat(os.fstat(fd), root.path.parent.stat()):
                raise OSError(errno.EIO, "fixture sync")
            original_sync(fd)

        with patch.object(os, "fsync", side_effect=fail_installed_shard), pytest.raises(files.PayloadUnavailableError) as error:
            store.acquire(DATA, deadline=monotonic() + 10)
        assert isinstance(error.value.__cause__, OSError) and error.value.__cause__.errno == errno.EIO
        assert root.path.read_bytes() == DATA
        _assert_state(root, "ACTIVE", 1, held=False)
        with ledger_db.connection() as conn:
            assert conn.scalar(select(attempts.c.state)) == "INVALIDATED"
        result = _step(root)
        assert result.ledger.closed and result.ledger.removed_bytes == len(DATA)
        assert not root.path.exists()
        _assert_state(root, "DELETED", 1, held=False)
        with ledger_db.connection() as conn:
            assert conn.scalar(select(reservations.c.origin)) == "ACTIVE"

    def test_only_attributed_terminal_temps_including_late_creation(self, root: _Root) -> None:
        ended, live = root.claim(), root.claim()
        temp = _temp(root, ended)
        sibling = _temp(root, live)
        temp.parent.mkdir(mode=0o700)
        wrong_shard = root.binding.root / "ab"
        wrong_shard.mkdir(mode=0o700)
        other_key = KEY[:2] + "a" * 62
        assert other_key != KEY and wrong_shard.name != KEY[:2]
        unknown = (
            sibling,
            temp.with_name(".wrong.tmp"),
            temp.with_name(f".{KEY}.{'0' * 32}.tmp"),
            temp.with_name(temp.name.replace(KEY, other_key)),
            wrong_shard / temp.name,
            root.binding.root / temp.name,
        )
        for path in (*unknown, temp):
            path.write_bytes(b"temp")
        with root.db.write_connection() as conn:
            abort_on(conn, root.binding, ended, disposition_id="ended")
        result = _step(root)
        assert {(item.shard, item.name) for item in result.preserved} == {
            (None if path.parent == root.binding.root else path.parent.name, path.name) for path in unknown
        }
        assert len(result.temps) == 1 and result.temps[0][1] is effects.TempResult.REMOVED
        assert result.temps[0][0].attempt_id == ended.attempt_id
        assert not temp.exists() and not result.ledger.dispositions
        with root.db.write_connection() as conn:
            reap_on(conn, root.binding, attempt_id=ended.attempt_id)
        temp.write_bytes(b"late")
        assert _step(root).temps == result.temps
        assert not temp.exists() and all(path.read_bytes() == b"temp" for path in unknown)

    def test_private_scan_pages_and_continues_a_limited_batch(self, root: _Root) -> None:
        names = {_orphan(root.binding, bytes([i])) for i in range(3)}
        policy = replace(_policy(), page_size=2, max_pages=1)
        contents = effects.nominate
        enumerated: list[str] = []

        def observed(binding: PayloadBinding) -> Generator[effects.CanonicalNomination]:
            for entry in contents(binding):
                assert isinstance(entry, effects.CanonicalNomination)
                enumerated.append(entry.sha256)
                yield entry

        visited = []
        with patch.object(effects, "nominate", side_effect=observed), _scan(root.db, root.binding, policy=policy) as scan:
            for index in range(60):
                result = scan.step()
                if index == 0:
                    assert len(enumerated) == 2 and len(result.ledger.nominated) == 1
                assert len(result.ledger.nominated) <= 2 and result.ledger.pages <= 1
                visited.extend(result.ledger.nominated)
                if not result.more:
                    break
            else:
                pytest.fail("bounded reconciliation did not exhaust the listing")
        assert sorted(visited) == sorted(names)
        assert sorted(enumerated) == sorted(names)
        assert all(not _file(root.binding, key).exists() for key in names)
        with root.db.connection() as conn:
            assert set(conn.scalars(select(permits.c.sha256).where(permits.c.state == "REMOVED"))) == names

    def test_binding_checked_before_enumeration(self, root: _Root) -> None:
        qualification = replace(_approval(root.db, root.binding), activation_id="")
        with patch.object(effects, "nominate") as listing, pytest.raises(PayloadBindingError, match="external activation"):
            reconciliation.ReconciliationScan(
                root.db, root.binding, qualification=qualification, cutoff=_cutoff(root.db), actor_id="operator", policy=_policy()
            )
        listing.assert_not_called()

    def test_incomplete_disposition_cannot_authorize_temp_cleanup(self, root: _Root) -> None:
        pending = root.claim()
        member = pending.members[0]
        assert member.temp_id is not None
        temp = _temp(root, pending)
        temp.parent.mkdir(mode=0o700)
        temp.write_bytes(b"preserve")
        # The attempt alone has a disposition. Neither member witness ended.
        with root.db.write_connection() as conn:
            assert (
                conn.execute(
                    attempts.update()
                    .where(attempts.c.attempt_id == pending.attempt_id)
                    .values(state="INVALIDATED", invalidated_at=read_landscape_decision_time(conn), disposition_id="partial")
                ).rowcount
                == 1
            )
        evidence = effects.TempCleanup(
            namespace=root.binding.namespace,
            attempt_id=pending.attempt_id,
            sha256=member.sha256,
            incarnation=member.incarnation,
            temp_id=member.temp_id,
            disposition_id="partial",
        )
        with purge(root.db, root.binding) as scope, pytest.raises(PayloadLedgerError, match="Missing terminal payload attempt"):
            effects.cleanup_temp(scope, evidence, local=_local(scope))
        assert temp.read_bytes() == b"preserve"


class TestSQLiteReconciliation(ReconciliationCases):
    """Exercise the SQLite authority on local storage."""
