"""Dedicated review grants on both Landscape engines."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import event, select
from structlog.testing import capture_logs

from elspeth.contracts.payload_identity import PayloadGrantError, ShareGrant
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_imports_table as imports
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger import grants as module
from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError, PayloadContentionError
from elspeth.core.payload_ledger.grants import ShareGrants
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root
from tests.fixtures.payload_files import SHARED, _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.payload_grants import _COPY, _DIGEST, _FILES, _SNAPSHOT, _deadline, _issue
from tests.fixtures.run_payload_admission import _admit


def _remint(service: ShareGrants, grant: ShareGrant):
    return service.remint(
        grant_id=grant.grant_id, snapshot_sha256=grant.grant_hash, expires_at=grant.expires_at, bearer_expires_at=grant.expires_at
    )


class GrantCases:
    @pytest.fixture
    def service(self, ledger_db: LandscapeDB, tmp_path: Path) -> ShareGrants:
        parent = provision_payload_root(ledger_db, tmp_path / "payloads")
        return ShareGrants(ledger_db, provision_share_root(ledger_db, parent))

    def test_dedicated_same_digest_no_parent_reads_or_accounting(self, service: ShareGrants) -> None:
        parent = provision_payload_root(service.db, service.binding.root.parent)
        assert _admit(service.db, parent.root, "parent", _SNAPSHOT) == _DIGEST
        with pytest.raises(PayloadGrantError):
            ShareGrants(service.db, parent)
        grant = _issue(service)
        assert grant.namespace == "shares" and grant.grant_hash == _DIGEST
        with service.db.connection() as conn:
            assert set(conn.execute(select(uses.c.namespace, uses.c.owner_kind, uses.c.purpose).where(uses.c.digest == _DIGEST))) == {
                ("parent", "RUN", "CONTENT"),
                ("shares", "GRANT", "SNAPSHOT"),
            }
        with service.hold(grant, expires_at=grant.expires_at) as held:
            assert held.grant == grant and held.snapshot_sha256 == _DIGEST
            assert held.retrieve(_DIGEST) == _SNAPSHOT
            for content in _FILES:
                assert held.retrieve(sha256(content).hexdigest()) == content
            with pytest.raises(PayloadGrantError):
                held.retrieve("0" * 64)
            _file(service.binding, _DIGEST).unlink()
            with pytest.raises(files.MissingPayloadError):
                held.retrieve(_DIGEST)
            with pytest.raises(files.MissingPayloadError):
                _remint(service, grant)
            assert _file(parent, _DIGEST).read_bytes() == _SNAPSHOT

    def test_visibility_is_transient(self, service: ShareGrants) -> None:
        shared = replace(service, policy=replace(service.policy, reopen_policy=SHARED))
        grant = _issue(shared)
        path = _file(service.binding, _DIGEST)
        with shared.hold(grant, expires_at=grant.expires_at) as held:
            hidden = path.rename(path.with_suffix(".hidden"))
            with pytest.raises(files.PayloadUnavailableError, match=r"has not shown this file yet.* Try again") as refused:
                held.retrieve(_DIGEST)
            assert refused.value.unseen_digest == _DIGEST
            hidden.rename(path)
            assert held.retrieve(_DIGEST) == _SNAPSHOT

    def test_remint_requires_exact_event_and_open_issue(self, service: ShareGrants) -> None:
        grant = _issue(service)
        with patch.object(files, "read", wraps=files.read) as read:
            held, data = _remint(service, grant)
            assert (held.grant, data) == (grant, _SNAPSHOT)
            read.assert_called_once()
        for bad in (
            replace(grant, grant_id="absent"),
            replace(grant, grant_hash="4" * 64),
            replace(grant, expires_at=grant.expires_at + timedelta(microseconds=1)),
        ):
            with pytest.raises(PayloadGrantError):
                _remint(service, bad)
        service.close(grant)
        service.close(grant)
        new = _issue(service)
        assert new.grant_id != grant.grant_id and new.grant_hash == grant.grant_hash
        with pytest.raises(PayloadGrantError):
            _remint(service, grant)
        with pytest.raises(PayloadGrantError):
            held.retrieve(_DIGEST)
        assert _remint(service, new)[1] == _SNAPSHOT

    def test_wrong_issue_refused_before_reads(self, service: ShareGrants) -> None:
        grant = _issue(service, scope="inspect")
        with patch.object(files, "read", side_effect=AssertionError("unexpected file read")):
            for bad in (
                replace(grant, namespace="parent"),
                replace(grant, grant_id="missing"),
                replace(grant, grant_hash="3" * 64),
                replace(grant, scope="import"),
                replace(grant, expires_at=grant.expires_at + timedelta(seconds=1)),
            ):
                with pytest.raises(PayloadGrantError), service.hold(bad, expires_at=grant.expires_at):
                    pytest.fail("accepted the wrong issue")
            with service.hold(grant, expires_at=grant.expires_at) as held:
                with pytest.raises(PayloadGrantError):
                    held.accept_import(import_id=held.import_id, destination_id="private", manifest_hash=_COPY)
                with service.db.read_only_connection(), pytest.raises(NestedAcquisitionError):
                    held.retrieve(_DIGEST)
        with service.db.connection() as conn:
            assert conn.scalars(select(imports.c.import_id)).all() == []

    def test_snapshot_and_files_have_independent_roles_even_on_identical_bytes(self, service: ShareGrants) -> None:
        grant = service.create(
            grant_id="same", scope="import", snapshot=_SNAPSHOT, files=(_SNAPSHOT, _FILES[0], _FILES[0]), expires_at=_deadline(service.db)
        )
        other = sha256(_FILES[0]).hexdigest()
        with service.hold(grant, expires_at=grant.expires_at) as held:
            assert held.file_sha256s == tuple(sorted((_DIGEST, other)))
            assert held.snapshot_sha256 == _DIGEST
        with service.db.connection() as conn:
            assert set(conn.execute(select(uses))) == {
                ("shares", "GRANT", "same", "SNAPSHOT", "", _DIGEST),
                ("shares", "GRANT", "same", "CONTENT", "", _DIGEST),
                ("shares", "GRANT", "same", "CONTENT", "", other),
            }

    @pytest.mark.parametrize("operation", ["remint", "snapshot", "file"])
    @pytest.mark.parametrize("change", ["close", "expire"])
    def test_issue_rechecked_after_io(self, service: ShareGrants, operation: str, change: str, monkeypatch: pytest.MonkeyPatch) -> None:
        grant = _issue(service)
        end = grant.expires_at - timedelta(minutes=1)
        read = files.read

        def change_after_read(*args, **kwargs):
            data = read(*args, **kwargs)
            if change == "close":
                service.close(grant)
            else:
                monkeypatch.setattr(module, "read_landscape_decision_time", lambda conn: end)
            return data

        with service.hold(grant, expires_at=end) as held, patch.object(files, "read", side_effect=change_after_read) as observed:
            with pytest.raises(PayloadGrantError):
                if operation == "remint":
                    service.remint(grant_id=grant.grant_id, snapshot_sha256=_DIGEST, expires_at=grant.expires_at, bearer_expires_at=end)
                else:
                    held.retrieve(_DIGEST if operation == "snapshot" else held.file_sha256s[0])
            observed.assert_called_once()

    def test_bounded_expiry_continues_past_a_damaged_issue(self, service: ShareGrants, monkeypatch: pytest.MonkeyPatch) -> None:
        bad, good, last = (_issue(service, grant_id=name) for name in ("a", "b", "c"))
        assert service.cleanup(limit=2) == 0
        monkeypatch.setattr(module, "read_landscape_decision_time", lambda conn: last.expires_at + timedelta(seconds=1))
        close = ShareGrants.close

        def damaged(self, grant, *, expired):
            if grant == bad:
                raise PayloadGrantError("damaged issue")
            close(self, grant, expired=expired)

        with patch.object(ShareGrants, "close", damaged), capture_logs() as logs:
            assert service.cleanup(limit=2) == 1
        assert [(log["event"], log["identifier"]) for log in logs if log["event"] == "share_expiry_refused"] == [
            ("share_expiry_refused", bad.grant_id)
        ]
        with service.db.connection() as conn:
            assert conn.scalars(select(grants.c.grant_id).where(grants.c.closed_at.is_not(None))).all() == [good.grant_id]
        assert service.cleanup(limit=2) == 2
        assert service.cleanup(limit=2) == 0

    def test_database_failure_stops_cleanup(self, service: ShareGrants) -> None:
        with patch.object(ShareGrants, "_transaction", side_effect=PayloadContentionError("busy")), pytest.raises(PayloadContentionError):
            service.cleanup(limit=1)

    def test_nested_grant_admission_refuses_before_checkout(self, service: ShareGrants) -> None:
        expiry = _deadline(service.db)
        observed: list[bool] = []

        def checkout(connection: object, record: object, proxy: object) -> None:
            observed.append(True)

        event.listen(service.db.engine, "checkout", checkout)
        try:
            with service.db.read_only_connection():
                assert observed
                observed.clear()
                with pytest.raises(NestedAcquisitionError):
                    service.create(grant_id="nested", scope="inspect", expires_at=expiry, snapshot=_SNAPSHOT, files=())
                assert not observed
            with service.db.connection() as conn:
                assert conn.scalar(select(grants.c.grant_id)) is None
        finally:
            event.remove(service.db.engine, "checkout", checkout)


class TestSQLiteGrants(GrantCases):
    """Issue, use and close grants on SQLite."""
