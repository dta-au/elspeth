"""Offline admission and coordinated restore on disposable, local targets."""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import stat
import subprocess
import sys
from dataclasses import replace
from multiprocessing.connection import Connection
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import activation, effects
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget, BackupSet, component_digest
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root, require_ready_payload_root


def test_missing_activation_never_admits_a_ready_pair_or_creates_control(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    root = tmp_path / "payloads"
    with LandscapeDB.from_url(url) as db:
        binding = provision_payload_root(db, root)
        assert require_ready_payload_root(db, root) == binding
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "deployment", 1)
    with pytest.raises(ActivationError):
        target.require_active()
    with pytest.raises(ActivationError), target.launch():
        pytest.fail("an unbound target was admitted")
    assert not tuple(control.iterdir())


def test_interrupted_provision_needs_explicit_exact_recovery(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    root = tmp_path / "payloads"
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "deployment", 1)
    with target.provision(url, root) as cold:
        assert cold.cold
        with LandscapeDB.from_url(url) as db:
            binding = provision_payload_root(db, root)
    with pytest.raises(ActivationError), target.launch():
        pytest.fail("COLD cannot admit work")
    with pytest.raises(ActivationError):
        cold.bind(binding)
    for bad in (target.provision(url, tmp_path / "other"), replace(target, generation=2).provision(url, root)):
        with pytest.raises(ActivationError), bad:
            pytest.fail("provision changed its mind")
    with target.provision(url, root) as resumed:
        active = resumed.bind(binding)
        assert not active.cold
        active.require_current()
        with target.launch() as peer:
            assert peer.activation_id == active.activation_id
            peer.require_binding(binding)
    with pytest.raises(ActivationError), target.provision(url, root):
        pytest.fail("reprovisioned an active target")
    with pytest.raises(ActivationError):
        replace(target, deployment_id="other").require_active()
    with pytest.raises(ActivationError):
        replace(target, generation=2).require_active()


def test_fresh_only_never_adopts_an_interrupted_cold_enrollment(tmp_path: Path) -> None:
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "deployment", 1)
    url, root = f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path / "payloads"
    with target.provision(url, root, fresh_only=True) as cold:
        assert cold.cold
    original = target.record_path.read_bytes()
    with pytest.raises(ActivationError), target.provision(url, root, fresh_only=True):
        pytest.fail("fresh enrollment adopted an existing COLD decision")
    assert target.record_path.read_bytes() == original
    with target.provision(url, root) as resumed:
        assert resumed.cold


def test_web_pair_checks_actual_destinations_and_bindings_including_aliases(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(data, target_is_directory=True)
    root = data / "payloads"
    url = f"sqlite:///{data / 'landscape.db'}"
    sessions = f"sqlite:///{data / 'sessions.db'}"
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "deployment", 1)
    with target.provision(url, root, session_url=sessions, data_dir=data, local_auth=True) as cold, LandscapeDB.from_url(url) as db:
        parent = provision_payload_root(db, root)
        with pytest.raises(ActivationError):
            cold.bind(parent)
        shares = provision_share_root(db, parent)
        active = cold.bind(parent, shares)
        active.require_binding(parent)
        active.require_binding(shares)
        active.require_landscape(f"sqlite:///{alias / 'landscape.db'}")
        active.require_payload_root(alias / "payloads")
        active.require_web(sessions, alias, local_auth=True)
        for wrong in (replace(parent, root=tmp_path), replace(shares, root_id=parent.root_id), replace(shares, store_id="0" * 32)):
            with pytest.raises(ActivationError):
                active.require_binding(wrong)
        with pytest.raises(ActivationError):
            active.require_landscape(sessions)
        with pytest.raises(ActivationError):
            active.require_web(url, data, local_auth=True)
        with pytest.raises(ActivationError):
            active.require_web(sessions, data, local_auth=False)
        with pytest.raises(ActivationError):
            active.require_payload_root(tmp_path)
        with pytest.raises(ActivationError):
            active.require_web(sessions, tmp_path, local_auth=True)


def _enroll(path: Path) -> ActivationTarget:
    control = path / "control"
    control.mkdir(parents=True)
    target = ActivationTarget(control / "record", "deployment", 1)
    root = path / "payloads"
    url = f"sqlite:///{path / 'landscape.db'}"
    with target.provision(url, root) as cold, LandscapeDB.from_url(url) as db:
        cold.bind(provision_payload_root(db, root))
    return target


def test_activation_refuses_extended_bindings_that_the_record_cannot_preserve(tmp_path: Path) -> None:
    class ExtendedBinding(PayloadBinding):
        extra_member = "other"

    target = _enroll(tmp_path)
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        binding = require_ready_payload_root(db, tmp_path / "payloads")
    with pytest.raises(ActivationError):
        target.require_active().require_binding(ExtendedBinding(binding.store_id, binding.namespace, binding.root_id, binding.root))


def test_activation_refuses_extended_backups_that_the_record_cannot_preserve(tmp_path: Path) -> None:
    class ExtendedBackup(BackupSet):
        extra_member: str

    target = _enroll(tmp_path)
    original = target.record_path.read_bytes()
    backup = ExtendedBackup(backup_id="extended", landscape="1" * 64, payloads="2" * 64, extra_member="other")
    with pytest.raises(ActivationError), target.restore(backup):
        pytest.fail("restore dropped an extra backup member")
    assert target.record_path.read_bytes() == original


def test_missing_record_cannot_reprovision_existing_or_schema_only_database(tmp_path: Path) -> None:
    target = _enroll(tmp_path)
    target.record_path.rename(tmp_path / "preserved")
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    empty_url = f"sqlite:///{tmp_path / 'new.db'}"
    schema_url = f"sqlite:///{tmp_path / 'schema.db'}"
    with LandscapeDB.from_url(schema_url):
        pass
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    for database, root in (
        (url, tmp_path / "payloads"),
        (url, empty_root),
        (schema_url, empty_root),
        (empty_url, tmp_path / "payloads"),
    ):
        with pytest.raises(ActivationError), target.provision(database, root):
            pytest.fail("missing record allowed replacement of an established store")
        assert not target.record_path.exists()
    with target.provision(empty_url, empty_root) as fresh:
        assert fresh.cold


@pytest.mark.parametrize("entry", ["blobs/hidden", "sessions.db", "auth.db", "landscape.db-wal", "payloads/.hidden"])
def test_first_enrollment_cannot_claim_a_populated_web_volume(tmp_path: Path, entry: str) -> None:
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "web", 1)
    data = tmp_path / "data"
    (data / entry).parent.mkdir(parents=True)
    (data / entry).write_bytes(b"old")
    with (
        pytest.raises(ActivationError),
        target.provision(
            f"sqlite:///{data / 'landscape.db'}",
            data / "payloads",
            session_url=f"sqlite:///{data / 'sessions.db'}",
            data_dir=data,
            local_auth=True,
        ),
    ):
        pytest.fail("claimed a populated Web target")
    assert not target.record_path.exists()
    assert (data / entry).read_bytes() == b"old"


def _hold_launch(target: ActivationTarget, pipe: Connection) -> None:
    with pipe, target.launch() as active:
        pipe.send(active.activation_id)
        pipe.recv()


def _preserve_sidecars(database: Path, destination: Path) -> None:
    # Even read-only admission of a WAL database may create these.
    destination.mkdir()
    for suffix in ("-wal", "-shm", "-journal"):
        path = Path(str(database) + suffix)
        if path.exists():
            path.rename(destination / path.name)


def test_restore_activation_survives_component_replacement(tmp_path: Path) -> None:
    target = _enroll(tmp_path)
    old = target.require_active()
    successor = replace(target, generation=2)
    source = tmp_path / "backup"
    _enroll(source)
    root = tmp_path / "payloads"
    database = tmp_path / "landscape.db"
    backup = BackupSet(
        backup_id="matched",
        landscape=component_digest(source / database.name),
        payloads=component_digest(source / root.name),
    )

    def offline() -> None:
        for pinned in (target, successor):
            with pytest.raises(ActivationError):
                pinned.require_active()
        with pytest.raises(ActivationError):
            old.require_current()

    with target.restore(backup):
        record = json.loads(target.record_path.read_bytes())
        assert record["state"] == "RESTORING"
        assert record["restore"]["drained"] is True
        assert record["restore"]["completed"] == []
        with pytest.raises(ActivationError, match="in use"):
            target.require_active()
    offline()
    with pytest.raises(ActivationError), target.restore(backup.model_copy(update={"backup_id": "different"})):
        pytest.fail("resumed with the wrong backup")
    with target.restore(backup) as operation:
        with pytest.raises(ActivationError):
            operation.complete("landscape")
        _preserve_sidecars(database, tmp_path / "outgoing")
        database.rename(tmp_path / "old.db")
        (source / database.name).rename(database)
    offline()
    with target.restore(backup) as operation:
        operation.complete("landscape")
        with pytest.raises(ActivationError):
            operation.activate()
        root.rename(tmp_path / "old-payloads")
        (source / root.name).rename(root)
    with LandscapeDB.from_url(f"sqlite:///{database}", create_tables=False, read_only=True) as restored:
        new_binding = require_ready_payload_root(restored, root)
    _preserve_sidecars(database, tmp_path / "post-check")
    offline()
    with target.restore(backup) as operation:
        extra = root / "unexpected"
        extra.write_bytes(b"same store, different backup")
        with pytest.raises(ActivationError):
            operation.complete("payloads")
        extra.rename(tmp_path / "excluded")
        operation.complete("payloads")
    offline()
    with target.restore(backup) as operation:
        (tmp_path / "excluded").rename(extra)
        with pytest.raises(ActivationError):
            operation.activate()
        extra.rename(tmp_path / "excluded")
        stale = Path(str(database) + "-shm")
        stale.write_bytes(b"old")
        with pytest.raises(ActivationError, match="self-contained"):
            operation.activate()
        stale.rename(tmp_path / "sidecar")
        assert operation.activate() == successor
    with pytest.raises(ActivationError):
        target.require_active()
    with pytest.raises(ActivationError):
        operation.complete("payloads")
    with successor.launch() as replacement:
        replacement.require_binding(new_binding)
        assert replacement.activation_id != old.activation_id
        extra.write_bytes(b"a normal write after activation")
        replacement.require_current()
    # A generation reached by restore can never be mistaken for a cold start.
    original = json.loads(target.record_path.read_bytes())
    proof = original["restore"]
    for invalid in (None, {**proof, "completed": ["landscape"]}, {**proof, "drained": False}, {**proof, "generation": 2}):
        target.record_path.write_text(json.dumps({**original, "restore": invalid}, separators=(",", ":")))
        with pytest.raises(ActivationError):
            successor.require_active()


def test_cold_restore_retries_after_successor_record_write_interruption(tmp_path: Path) -> None:
    target = _enroll(tmp_path)
    database = tmp_path / "landscape.db"
    with database.open("rb") as stream:
        assert stream.read(20)[18:20] == b"\x02\x02"
    backup = BackupSet(backup_id="cold", landscape=component_digest(database), payloads=component_digest(tmp_path / "payloads"))
    before = component_digest(tmp_path)
    with target.restore(backup) as operation:
        operation.complete("landscape")
        operation.complete("payloads")
        ready = component_digest(tmp_path)
        assert ready != before
        with patch.object(activation._Control, "write", side_effect=InterruptedError), pytest.raises(InterruptedError):
            operation.activate()
    assert component_digest(tmp_path) == ready
    with pytest.raises(ActivationError, match="offline"):
        target.require_active()
    with pytest.raises(ActivationError):
        target.confirm_restored(backup)
    with target.restore(backup) as resumed:
        successor = resumed.activate()
    assert successor == replace(target, generation=2)
    successor.require_active()
    assert not Path(f"{database}-shm").exists()
    assert not Path(f"{database}-wal").exists()


def test_lost_activation_reply_requires_exact_completed_successor(tmp_path: Path) -> None:
    outgoing = _enroll(tmp_path)
    source = tmp_path / "backup"
    _enroll(source)
    database, root = tmp_path / "landscape.db", tmp_path / "payloads"
    backup = BackupSet(
        backup_id="selected", landscape=component_digest(source / database.name), payloads=component_digest(source / root.name)
    )
    write = activation._Control.write

    def lose_reply(control: activation._Control, record: activation._Record, *, successor: ActivationTarget) -> None:
        write(control, record, successor=successor)
        raise InterruptedError("lost acknowledgement")

    with outgoing.restore(backup) as operation:
        for path in (database, root):
            path.rename(tmp_path / f"old-{path.name}")
            (source / path.name).rename(path)
        operation.complete("landscape")
        operation.complete("payloads")
        with patch.object(activation._Control, "write", lose_reply), pytest.raises(InterruptedError, match="lost acknowledgement"):
            operation.activate()

    installed = component_digest(tmp_path)
    published = outgoing.record_path.stat()
    with pytest.raises(ActivationError):
        outgoing.require_active()
    for wrong in (backup.model_copy(update={"backup_id": "other"}), backup.model_copy(update={"landscape": "0" * 64})):
        with pytest.raises(ActivationError):
            outgoing.confirm_restored(wrong)
    with pytest.raises(ActivationError):
        replace(outgoing, deployment_id="unrelated").confirm_restored(backup)
    successor = outgoing.confirm_restored(backup, passphrase=None)
    assert successor == replace(outgoing, generation=outgoing.generation + 1)
    assert outgoing.confirm_restored(backup) == successor
    with successor.launch(), pytest.raises(ActivationError):
        outgoing.confirm_restored(backup)
    assert component_digest(tmp_path) == installed
    assert os.path.samestat(published, outgoing.record_path.stat())

    extra = root / "changed"
    extra.write_bytes(b"later write")
    with pytest.raises(ActivationError):
        outgoing.confirm_restored(backup)
    extra.rename(tmp_path / "preserved")
    database.rename(tmp_path / "installed.db")
    database.write_bytes(b"changed")
    with pytest.raises(ActivationError):
        outgoing.confirm_restored(backup)
    database.rename(tmp_path / "preserved.db")
    (tmp_path / "installed.db").rename(database)
    with successor.restore(backup) as later:
        later.complete("landscape")
        later.complete("payloads")
        next_target = later.activate()
    assert successor.confirm_restored(backup) == next_target
    with pytest.raises(ActivationError):
        outgoing.confirm_restored(backup)


def test_rejected_installed_drain_can_be_checked_again_without_changing_the_backup(tmp_path: Path) -> None:
    from tests.unit.core.payload_ledger.test_issuance import _open

    target = _enroll(tmp_path)
    incoming = tmp_path / "incoming"
    _enroll(incoming)
    database, root = incoming / "landscape.db", incoming / "payloads"
    with LandscapeDB.from_url(f"sqlite:///{database}") as db:
        _open(db, require_ready_payload_root(db, root))
    backup = BackupSet(backup_id="blocked", landscape=component_digest(database), payloads=component_digest(root))
    with target.restore(backup) as operation:
        (tmp_path / database.name).rename(tmp_path / "outgoing.db")
        (tmp_path / root.name).rename(tmp_path / "outgoing-payloads")
        database.rename(tmp_path / database.name)
        root.rename(tmp_path / root.name)
        operation.complete("landscape")
        operation.complete("payloads")
    before = component_digest(tmp_path)
    for _ in range(2):
        with target.restore(backup) as resumed, pytest.raises(ActivationError, match="drain"):
            resumed.activate()
        assert component_digest(tmp_path) == before
        with pytest.raises(ActivationError, match="offline"):
            target.require_active()


def test_incomplete_outgoing_sidecars_refuse_preflight_without_changing_activation(tmp_path: Path) -> None:
    target = _enroll(tmp_path)
    database = tmp_path / "landscape.db"
    backup = BackupSet(backup_id="cold", landscape=component_digest(database), payloads=component_digest(tmp_path / "payloads"))
    Path(f"{database}-wal").write_bytes(b"unpaired")
    before = component_digest(tmp_path)
    with pytest.raises(ActivationError), target.restore(backup):
        pytest.fail("accepted an unpaired WAL")
    assert component_digest(tmp_path) == before
    target.require_active()


def test_live_launcher_blocks_restore_even_before_its_first_db_open(tmp_path: Path) -> None:
    target = _enroll(tmp_path)
    backup = BackupSet(
        backup_id="original", landscape=component_digest(tmp_path / "landscape.db"), payloads=component_digest(tmp_path / "payloads")
    )
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_hold_launch, args=(target, child))
    process.start()
    child.close()
    try:
        assert parent.recv() == target.require_active().activation_id
        with pytest.raises(ActivationError), target.restore(backup):
            pytest.fail("issued a replacement permit while a launcher was alive")
    finally:
        parent.send("release")
        parent.close()
        process.join()
    assert process.exitcode == 0
    with target.restore(backup):
        pass


@pytest.mark.parametrize("issued", [False, True])
def test_unresolved_executor_blocks_first_replacement_without_stranding_service(tmp_path: Path, issued: bool) -> None:
    from elspeth.core.payload_ledger import issuance
    from tests.unit.core.payload_ledger.test_issuance import X, _open, reserve_for_test

    target = _enroll(tmp_path)
    database = tmp_path / "landscape.db"
    root = tmp_path / "payloads"
    backup = BackupSet(backup_id="previous", landscape=component_digest(database), payloads=component_digest(root))
    original = target.record_path.read_bytes()
    with target.launch(), LandscapeDB.from_url(f"sqlite:///{database}") as db:
        binding = require_ready_payload_root(db, root)
        epoch = _open(db, binding)
        if issued:
            reservation = reserve_for_test(db, binding, epoch, sha256=X)
            with db.write_connection() as conn:
                issuance.issue_on(conn, binding, reservation, issuance_id="unresolved")
    for _ in range(2):
        with pytest.raises(ActivationError, match="drain"), target.restore(backup):
            pytest.fail("issued a replacement permit despite an unresolved executor")
        assert target.record_path.read_bytes() == original
        with target.launch() as active:
            active.verify_existing()


def _pause_after_open(target: ActivationTarget, url: str, root: Path, pipe: Connection) -> None:
    from tests.unit.core.payload_ledger.test_arbitration import purge
    from tests.unit.core.payload_ledger.test_effects import _local

    with pipe, target.launch(), LandscapeDB.from_url(url) as db, purge(db, require_ready_payload_root(db, root)) as scope:
        issuer = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="lost", local=_local(scope))
        pipe.send(issuer.epoch)
        pipe.recv()


@pytest.mark.timing_sensitive
def test_successor_close_does_not_prove_lost_executor_exit(tmp_path: Path) -> None:
    from elspeth.core.payload_ledger import issuance
    from tests.unit.core.payload_ledger.test_arbitration import purge
    from tests.unit.core.payload_ledger.test_effects import _local

    target = _enroll(tmp_path)
    database, root = tmp_path / "landscape.db", tmp_path / "payloads"
    url = f"sqlite:///{database}"
    backup = BackupSet(backup_id="previous", landscape=component_digest(database), payloads=component_digest(root))
    original = target.record_path.read_bytes()
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    with parent, child:
        process = context.Process(target=_pause_after_open, args=(target, url, root, child))
        process.start()
        try:
            child.close()
            assert parent.poll(30)
            lost = parent.recv()
        finally:
            if process.is_alive():
                process.kill()
            process.join(20)
            assert process.exitcode == -signal.SIGKILL
            process.close()

    with target.launch(), LandscapeDB.from_url(url) as db:
        binding = require_ready_payload_root(db, root)
        with purge(db, binding) as scope:
            successor = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="successor", local=_local(scope))
            joined = successor.join()
            with scope.transaction() as conn:
                issuance.close_epoch_on(conn, binding, joined, close_id="done")
        with db.read_only_connection() as conn:
            assert issuance.confirm_close_on(conn, successor.epoch, close_id="done")
            assert issuance.confirm_epoch_on(conn, lost)

    with pytest.raises(ActivationError, match="drain"), target.restore(backup):
        pytest.fail("the restore controller has no independent evidence of the lost executor's exit")
    assert target.record_path.read_bytes() == original
    with target.launch() as active:
        active.verify_existing()


@pytest.mark.parametrize("missing", [None, "sessions.db", "auth.db"])
def test_web_restore_requires_actual_grants_files_sessions_blobs_and_auth(tmp_path: Path, missing: str | None) -> None:
    from elspeth.core.payload_ledger.grants import ShareGrants
    from elspeth.web.auth.local import LocalAuthProvider
    from elspeth.web.sessions.engine import create_session_engine
    from elspeth.web.sessions.schema import initialize_session_schema
    from tests.unit.core.payload_ledger.test_grants import _issue

    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "web", 1)
    data = tmp_path / "data"
    data.mkdir()
    root, blobs = data / "payloads", data / "blobs"
    database, sessions, auth = data / "audit.db", data / "sessions.db", data / "auth.db"
    url, session_url = f"sqlite:///{database}", f"sqlite:///{sessions}"
    with target.provision(url, root, session_url=session_url, data_dir=data, local_auth=True) as cold, LandscapeDB.from_url(url) as db:
        parent = provision_payload_root(db, root)
        shares = provision_share_root(db, parent)
        (root / "library").mkdir()
        blobs.mkdir()
        engine = create_session_engine(session_url)
        try:
            initialize_session_schema(engine)
        finally:
            engine.dispose()
        LocalAuthProvider.for_account_administration(auth, retire_identity=lambda *_: pytest.fail("unexpected identity change"))
        cold.bind(parent, shares)
        grant = _issue(ShareGrants(db, shares))
    backup = BackupSet(
        backup_id="web",
        landscape=component_digest(database),
        payloads=component_digest(root),
        sessions=component_digest(sessions),
        blobs=component_digest(blobs),
        auth=component_digest(auth),
    )
    for role in ("sessions", "blobs", "auth"):
        with pytest.raises(ActivationError), target.restore(backup.model_copy(update={role: None})):
            pytest.fail(f"incomplete Web recovery omitted {role}")
    if missing is not None:
        (data / missing).rename(tmp_path / missing)
    with target.restore(backup) as operation:
        if missing is not None:
            assert not (data / missing).exists()
            with pytest.raises(ActivationError, match="self-contained"):
                operation.complete("sessions" if missing == "sessions.db" else "auth")
            (tmp_path / missing).rename(data / missing)
        _preserve_sidecars(database, tmp_path / "preserved")
        _preserve_sidecars(sessions, tmp_path / "session-sidecars")
        operation.complete("landscape")
        share_file = shares.root / grant.grant_hash[:2] / grant.grant_hash
        share_file.rename(tmp_path / "saved")
        with pytest.raises(ActivationError):
            operation.complete("payloads")
        (tmp_path / "saved").rename(share_file)
        operation.complete("payloads")
        operation.complete("sessions")
        operation.complete("blobs")
        with pytest.raises(ActivationError):
            operation.activate()
    with pytest.raises(ActivationError):
        target.require_active()
    with target.restore(backup) as operation:
        operation.complete("auth")
        successor = operation.activate()
    with successor.launch() as active:
        active.require_binding(parent)
        active.require_binding(shares)
        active.require_web(session_url, data, local_auth=True)


def test_local_profile_excludes_shared_transient_or_overlapping_control(tmp_path: Path) -> None:
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "deployment", 1)
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    root = tmp_path / "payloads"
    for bad in (target.provision(url, root, shared=True), target.provision("sqlite:///:memory:", root), target.provision(url, control)):
        with pytest.raises(ActivationError), bad:
            pytest.fail("unsupported control target")
    assert not target.record_path.exists()


@pytest.mark.parametrize(
    "destination", ["control", "landscape.db", "payloads", "payloads/library", "payloads/shares", "sessions.db", "blobs", "auth.db"]
)
def test_unqualified_mount_prevents_launch_and_restore(tmp_path: Path, destination: str, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    root = data / "payloads"
    data.mkdir()
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "web", 1)
    url = f"sqlite:///{data / 'landscape.db'}"
    sessions = f"sqlite:///{data / 'sessions.db'}"
    with target.provision(url, root, session_url=sessions, data_dir=data, local_auth=True) as cold, LandscapeDB.from_url(url) as db:
        parent = provision_payload_root(db, root)
        (root / "library").mkdir()
        (data / "blobs").mkdir()
        (data / "sessions.db").touch()
        (data / "auth.db").touch()
        cold.bind(parent, provision_share_root(db, parent))
    target.require_active()
    original = target.record_path.read_bytes()
    observe = effects._observe_mount
    rejected = (control if destination == "control" else data / destination).stat()

    def observe_with_remote_mount(fd: int) -> effects.MountObservation:
        mount = observe(fd)
        if os.path.samestat(os.fstat(fd), rejected):
            return replace(mount, filesystem="nfs")
        return mount

    monkeypatch.setattr(effects, "_observe_mount", observe_with_remote_mount)
    with pytest.raises(ActivationError, match="mount"):
        target.require_active()
    backup = BackupSet(backup_id="previous", landscape="1" * 64, payloads="2" * 64, sessions="3" * 64, blobs="4" * 64, auth="5" * 64)
    with pytest.raises(ActivationError, match="mount"), target.restore(backup):
        pytest.fail("unqualified local destination")
    assert target.record_path.read_bytes() == original


def test_service_group_cannot_have_write_access_to_control_directory(tmp_path: Path) -> None:
    control = tmp_path / "control"
    control.mkdir()
    control.chmod(0o2770)
    target = ActivationTarget(control / "record", "web", 1)
    with pytest.raises(ActivationError), target.provision(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path / "payloads"):
        pytest.fail("service could replace the operator record")
    assert not tuple(control.iterdir())


@pytest.mark.parametrize("mode", [0o660, 0o604, 0o640])
def test_private_record_refuses_permission_drift(tmp_path: Path, mode: int) -> None:
    target = _enroll(tmp_path)
    target.record_path.chmod(mode)
    with pytest.raises(ActivationError):
        target.require_active()


def test_malformed_or_nonregular_record_cannot_replace_an_active_one(tmp_path: Path) -> None:
    target = _enroll(tmp_path)
    original = target.record_path.read_bytes()
    for corrupt in (b"{}", original[:-1], original + b" ", b'{"state":"RESTORING",' + original[1:], b"x" * 65537):
        target.record_path.write_bytes(corrupt)
        with pytest.raises(ActivationError):
            target.require_active()
    preserved = tmp_path / "preserved"
    target.record_path.rename(preserved)
    preserved.write_bytes(original)
    target.record_path.symlink_to(preserved)
    with pytest.raises(ActivationError):
        target.require_active()


@pytest.mark.parametrize("optimized", [False, True])
def test_restoring_with_web_evidence_but_no_sessions_target_refuses(tmp_path: Path, optimized: bool) -> None:
    target = _enroll(tmp_path)
    with target.restore(BackupSet(backup_id="web", landscape="1" * 64, payloads="2" * 64)):
        pass
    raw = json.loads(target.record_path.read_bytes())
    raw["stores"]["data"] = str(tmp_path / "data")
    raw["restore"]["backup"].update(sessions="3" * 64, blobs="4" * 64)
    target.record_path.write_text(json.dumps(raw, separators=(",", ":")))
    if optimized:
        # Only the application runs with assertions stripped. Keep pytest's
        # assertions enabled in the parent.
        probe = """
import sys
from pathlib import Path
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget
try:
    ActivationTarget(Path(sys.argv[1]), "deployment", 1).require_active()
except ActivationError:
    sys.exit(0)
sys.exit(2)
"""
        subprocess.run([sys.executable, "-O", "-c", probe, str(target.record_path)], check=True)
        return
    with pytest.raises(ActivationError):
        target.require_active()


def test_existing_checks_require_current_schema_and_bound_files_without_repair(tmp_path: Path) -> None:
    from elspeth.core.payload_ledger.provisioning import IDENTITY_RECORD_NAME
    from tests.unit.core.payload_ledger.test_issuance import _open

    target = _enroll(tmp_path)
    database = tmp_path / "landscape.db"
    root = tmp_path / "payloads"
    with target.launch() as active:
        with LandscapeDB.from_url(f"sqlite:///{database}") as db:
            _open(db, require_ready_payload_root(db, root))
        # An open epoch is a restore restriction. Normal readers are allowed.
        active.verify_existing()
        identity = root / IDENTITY_RECORD_NAME
        identity.rename(tmp_path / "saved")
        with pytest.raises(ActivationError):
            active.verify_existing()
        assert not identity.exists()
        (tmp_path / "saved").rename(identity)
        _preserve_sidecars(database, tmp_path / "sidecars")
        database.rename(tmp_path / "old.db")
        with pytest.raises(ActivationError):
            active.verify_existing()
        assert not database.exists()
        database.touch()
        with pytest.raises(ActivationError):
            active.verify_existing()
        assert database.stat().st_size == 0


@pytest.mark.parametrize(("directory_mode", "record_mode"), [(0o700, 0o600), (0o2750, 0o640)])
def test_private_record_or_operator_selected_read_only_service_group_survives_replacement(
    tmp_path: Path, directory_mode: int, record_mode: int
) -> None:
    directory = tmp_path / "control"
    directory.mkdir()
    directory.chmod(directory_mode)
    target = ActivationTarget(directory / "record", "service", 1)
    database, payloads = tmp_path / "audit.db", tmp_path / "payloads"
    url = f"sqlite:///{database}"

    def verify_mode() -> None:
        info = target.record_path.stat()
        assert stat.S_IMODE(info.st_mode) == record_mode
        assert info.st_gid == directory.stat().st_gid
        assert stat.S_IMODE(directory.stat().st_mode) == directory_mode

    mask = os.umask(0o077)
    try:
        with target.provision(url, payloads) as cold, LandscapeDB.from_url(url) as db:
            verify_mode()
            cold.bind(provision_payload_root(db, payloads))
            verify_mode()
        with target.restore(
            BackupSet(backup_id="set", landscape=component_digest(database), payloads=component_digest(payloads))
        ) as restore:
            verify_mode()
            _preserve_sidecars(database, tmp_path / "sides")
            restore.complete("landscape")
            restore.complete("payloads")
            restore.activate()
            verify_mode()
    finally:
        os.umask(mask)
