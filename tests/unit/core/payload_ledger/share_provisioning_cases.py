"""Shared SQLite and PostgreSQL checks for the dedicated share payload root."""

import os
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadProvisioningState
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.payload_ledger import provisioning
from elspeth.core.payload_ledger.binding import PayloadBindingError, recheck_payload_binding
from tests.unit.core.payload_ledger.provisioning_cases import listing, lock_bytes, plant_registration, record_bytes, temp_name


def _registrations(db: LandscapeDB) -> dict[str, tuple[str, str, str]]:
    with db.connection() as conn:
        return {row.namespace: (row.store_id, row.root_id, row.state) for row in conn.execute(select(namespaces))}


class ShareProvisioningCases:
    def test_snapshot_checks_the_exact_database_registration_without_file_access(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        parent = provisioning.provision_payload_root(ledger_db, tmp_path / "payloads")
        shares = provisioning.provision_share_root(ledger_db, parent)
        before = _registrations(ledger_db)
        with ledger_db.engine.connect() as conn, pytest.raises(PayloadBindingError, match="caller"):
            provisioning.require_ready_registration_on(conn, parent)
        with ledger_db.read_only_connection() as conn:
            for binding in (parent, shares):
                provisioning.require_ready_registration_on(conn, binding)
                provisioning.require_ready_registration_on(conn, replace(binding, root=tmp_path / "absent"))
                for wrong in (
                    replace(binding, namespace="unknown"),
                    replace(binding, namespace="shares" if binding is parent else "parent"),
                    replace(binding, root_id="1" * 32),
                    replace(binding, store_id="2" * 32),
                ):
                    with pytest.raises(PayloadBindingError):
                        provisioning.require_ready_registration_on(conn, wrong)
        assert not (tmp_path / "absent").exists()
        assert _registrations(ledger_db) == before

    def test_provisioning_never_changes_permissions_through_a_replaced_root(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "payloads"
        other = tmp_path / "other"
        other.mkdir()
        other.chmod(0o750)
        before = other.stat().st_mode
        mkdir = os.mkdir

        def replace_created_directory(path: str | Path, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            mkdir(path, mode, dir_fd=dir_fd)
            if path == root:
                root.rmdir()
                root.symlink_to(other, target_is_directory=True)

        with monkeypatch.context() as patch:
            patch.setattr(os, "mkdir", replace_created_directory)
            with pytest.raises(provisioning.PayloadProvisioningError):
                provisioning.provision_payload_root(ledger_db, root)
        assert root.is_symlink()
        assert other.stat().st_mode == before
        assert list(other.iterdir()) == []
        assert _registrations(ledger_db)["parent"][2] == PayloadProvisioningState.PENDING

    def test_parent_preflight_preserves_a_new_or_ready_root(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payloads"
        provisioning.preflight_payload_root(None, root)
        provisioning.preflight_payload_root(ledger_db, root)
        assert not root.exists()
        root.mkdir(mode=0o700)
        provisioning.preflight_payload_root(None, root)
        assert list(root.iterdir()) == []
        assert _registrations(ledger_db) == {}
        parent = provisioning.provision_payload_root(ledger_db, root)
        before = _registrations(ledger_db)
        files = {file: file.read_bytes() for file in root.iterdir()}
        provisioning.preflight_payload_root(ledger_db, root)
        with pytest.raises(PayloadBindingError):
            provisioning.preflight_payload_root(None, root)
        with pytest.raises(PayloadBindingError):
            provisioning.preflight_payload_root(ledger_db, tmp_path / "other")
        assert _registrations(ledger_db) == before
        assert {file: file.read_bytes() for file in root.iterdir()} == files
        assert provisioning.require_ready_payload_root(ledger_db, root) == parent

    @pytest.mark.parametrize("state", ["symlink", "other-link", "recorded-directory", "wrong-lock", "unlinked-temp"])
    def test_parent_preflight_refuses_invalid_interrupted_files(self, ledger_db: LandscapeDB, tmp_path: Path, state: str) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        root.mkdir(mode=0o700)
        temp = root / temp_name()
        if state == "symlink":
            temp.symlink_to(tmp_path / "absent")
        elif state == "other-link":
            temp.write_bytes(b"partial")
            (tmp_path / "other").hardlink_to(temp)
        else:
            (root / provisioning.IDENTITY_RECORD_NAME).write_bytes(record_bytes())
            if state == "recorded-directory":
                temp.mkdir()
            elif state == "wrong-lock":
                (root / provisioning.LOCK_NAME).write_bytes(b"wrong")
            else:
                (root / provisioning.LOCK_NAME).write_bytes(lock_bytes())
                temp.write_bytes(lock_bytes())
        before = listing(root), _registrations(ledger_db)
        with pytest.raises((PayloadBindingError, provisioning.PayloadProvisioningError)):
            provisioning.preflight_payload_root(ledger_db, root)
        assert (listing(root), _registrations(ledger_db)) == before

    def test_parent_preflight_accepts_interrupted_publication_without_repair(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        root.mkdir(mode=0o700)
        temp = root / temp_name()
        for name, content in ((provisioning.IDENTITY_RECORD_NAME, record_bytes()), (provisioning.LOCK_NAME, lock_bytes())):
            temp.write_bytes(content)
            provisioning.preflight_payload_root(ledger_db, root)
            (root / name).hardlink_to(temp)
            before = listing(root), _registrations(ledger_db)
            provisioning.preflight_payload_root(ledger_db, root)
            assert (listing(root), _registrations(ledger_db)) == before
            temp.unlink()
            provisioning.preflight_payload_root(ledger_db, root)
        assert _registrations(ledger_db)["parent"][2] == PayloadProvisioningState.PENDING
        assert provisioning.provision_payload_root(ledger_db, root).namespace == "parent"

    def test_parent_preflight_refuses_unknown_or_unsafe_roots(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payloads"
        root.mkdir(mode=0o700)
        link = tmp_path / "link"
        link.symlink_to(root, target_is_directory=True)
        with pytest.raises(provisioning.PayloadProvisioningError, match="symbolic link"):
            provisioning.preflight_payload_root(None, link)
        root.chmod(0o770)
        with pytest.raises(provisioning.PayloadProvisioningError, match="group/world-writable"):
            provisioning.preflight_payload_root(None, root)
        root.chmod(0o700)
        unrelated = root / "existing"
        unrelated.write_bytes(b"untouched")
        for db in (None, ledger_db):
            with pytest.raises(provisioning.PayloadRootPopulatedError):
                provisioning.preflight_payload_root(db, root)
        assert list(root.iterdir()) == [unrelated]
        assert unrelated.read_bytes() == b"untouched"
        assert _registrations(ledger_db) == {}

    def test_opening_a_missing_or_pending_parent_has_no_side_effects(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "payloads"
        with pytest.raises(PayloadBindingError):
            provisioning.require_ready_payload_root(ledger_db, root)
        assert not root.exists()
        assert _registrations(ledger_db) == {}

        with monkeypatch.context() as patch:
            patch.setattr(provisioning, "_publish_identity", _interrupt_publication)
            with pytest.raises(InterruptedError):
                provisioning.provision_payload_root(ledger_db, root)
        before = _registrations(ledger_db)
        assert before["parent"][2] == PayloadProvisioningState.PENDING
        provisioning.preflight_payload_root(ledger_db, root)
        with pytest.raises(PayloadBindingError):
            provisioning.require_ready_payload_root(ledger_db, root)
        assert list(root.iterdir()) == []
        assert _registrations(ledger_db) == before
        parent = provisioning.provision_payload_root(ledger_db, root)
        assert provisioning.require_ready_payload_root(ledger_db, root) == parent

    def test_share_has_a_distinct_ready_root_under_the_same_store(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        parent = provisioning.provision_payload_root(ledger_db, tmp_path / "payloads")
        share = provisioning.provision_share_root(ledger_db, parent)
        assert share.root == parent.root / "shares"
        assert share.namespace == provisioning.SHARE_NAMESPACE == "shares"
        assert share.store_id == parent.store_id
        assert share.root_id != parent.root_id
        before = _registrations(ledger_db)
        assert before == {
            "parent": (parent.store_id, parent.root_id, PayloadProvisioningState.READY),
            "shares": (parent.store_id, share.root_id, PayloadProvisioningState.READY),
        }
        with ledger_db.write_connection() as conn:
            recheck_payload_binding(conn, parent)
            recheck_payload_binding(conn, share)
        assert provisioning.provision_share_root(ledger_db, parent) == share
        assert provisioning.provision_payload_root(ledger_db, parent.root) == parent
        with pytest.raises(PayloadBindingError):
            provisioning.provision_payload_root(ledger_db, share.root)
        with pytest.raises(PayloadBindingError):
            provisioning.require_ready_payload_root(ledger_db, share.root)
        with pytest.raises(PayloadBindingError):
            provisioning.provision_share_root(ledger_db, share)
        assert not (share.root / "shares").exists()
        (share.root / provisioning.LOCK_NAME).unlink()
        with pytest.raises(PayloadBindingError):
            provisioning.provision_share_root(ledger_db, parent)
        assert not (share.root / provisioning.LOCK_NAME).exists()
        assert _registrations(ledger_db) == before

    def test_share_refuses_an_unmatched_populated_root(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        parent = provisioning.provision_payload_root(ledger_db, tmp_path / "payloads")
        before = _registrations(ledger_db)
        root = parent.root / "shares"
        root.mkdir()
        unrelated = root / "existing"
        unrelated.write_bytes(b"untouched")
        with pytest.raises(provisioning.PayloadRootPopulatedError):
            provisioning.provision_share_root(ledger_db, parent)
        assert list(root.iterdir()) == [unrelated]
        assert unrelated.read_bytes() == b"untouched"
        assert _registrations(ledger_db) == before

    def test_share_requires_the_exact_ready_parent(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        parent = provisioning.provision_payload_root(ledger_db, tmp_path / "payloads")
        before = _registrations(ledger_db)
        other_path = tmp_path / "other-root"
        with LandscapeDB.in_memory() as other:
            other_parent = provisioning.provision_payload_root(other, other_path)
            for wrong in (other_parent, replace(parent, root=other_path), replace(parent, root_id=other_parent.root_id)):
                with pytest.raises(PayloadBindingError):
                    provisioning.provision_share_root(ledger_db, wrong)
            assert not (other_path / "shares").exists()
        assert not (parent.root / "shares").exists()
        assert _registrations(ledger_db) == before

    def test_share_recovers_only_its_own_pending_registration(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parent = provisioning.provision_payload_root(ledger_db, tmp_path / "payloads")
        with monkeypatch.context() as patch:
            patch.setattr(provisioning, "_publish_identity", _interrupt_publication)
            with pytest.raises(InterruptedError):
                provisioning.provision_share_root(ledger_db, parent)
        before = _registrations(ledger_db)
        assert before["shares"][2] == PayloadProvisioningState.PENDING
        with ledger_db.read_only_connection() as conn, pytest.raises(PayloadBindingError):
            provisioning.require_ready_registration_on(
                conn, replace(parent, namespace="shares", root_id=before["shares"][1], root=parent.root / "shares")
            )
        assert provisioning.require_ready_payload_root(ledger_db, parent.root) == parent
        share = provisioning.provision_share_root(ledger_db, parent)
        assert share.root_id == before["shares"][1]
        assert _registrations(ledger_db)["shares"] == (parent.store_id, share.root_id, PayloadProvisioningState.READY)

    def test_share_refuses_if_parent_loses_readiness_before_admission(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parent = provisioning.provision_payload_root(ledger_db, tmp_path / "payloads")
        publish = provisioning._publish_identity

        def change_parent_lock(root: Path, identity: provisioning._RootIdentity) -> None:
            publish(root, identity)
            (parent.root / provisioning.LOCK_NAME).write_bytes(b"changed")

        monkeypatch.setattr(provisioning, "_publish_identity", change_parent_lock)
        with pytest.raises(PayloadBindingError, match="payload lock differs"):
            provisioning.provision_share_root(ledger_db, parent)
        assert _registrations(ledger_db)["shares"][2] == PayloadProvisioningState.PENDING


def _interrupt_publication(root: Path, identity: object) -> None:
    raise InterruptedError("interrupted after the pending registration")
