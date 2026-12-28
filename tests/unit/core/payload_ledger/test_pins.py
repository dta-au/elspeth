"""Membership and the final decision for each private copy."""

from dataclasses import replace
from datetime import UTC, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_identity import ImportAcceptance, PayloadGrantError, PayloadLedgerError, ShareGrant
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_imports_table as imports
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger import grants as module
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.grants import ImportPending, ShareGrants
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.payload_grants import _COPY, _DIGEST, _FILES, _issue, make_share
from tests.helpers.payload_faults import at_owner_commit

type Share = tuple[ShareGrants, ShareGrant]


def _lost_reply() -> None:
    raise OSError("lost reply")


class MembershipCases:
    @pytest.fixture
    def share(self, ledger_db: LandscapeDB, tmp_path: Path) -> Share:
        return make_share(ledger_db, tmp_path)

    @pytest.mark.parametrize("after", [False, True])
    def test_grant_and_members_rollback_or_commit_together(self, share: Share, after: bool) -> None:
        service, original = share
        db = service.db
        with at_owner_commit(db, _lost_reply, after=after), pytest.raises(PayloadCommitUnknown):
            _issue(service, grant_id="second")
        with db.read_only_connection() as conn:
            assert set(conn.scalars(select(grants.c.grant_id))) == ({original.grant_id, "second"} if after else {original.grant_id})
            observed = set(conn.execute(select(uses).where(uses.c.owner_id == "second")))
        expected = {
            ("shares", "GRANT", "second", "SNAPSHOT", "", _DIGEST),
            *(("shares", "GRANT", "second", "CONTENT", "", sha256(f).hexdigest()) for f in _FILES),
        }
        assert observed == (expected if after else set())
        if not after:
            _issue(service, grant_id="second")
        with db.read_only_connection() as conn:
            assert set(conn.execute(select(uses).where(uses.c.owner_id == "second"))) == expected

    def test_exact_members_and_binding(self, share: Share, monkeypatch: pytest.MonkeyPatch) -> None:
        service, grant = share
        monkeypatch.setattr(module, "_PAGE", 1)
        with service.hold(grant, expires_at=grant.expires_at) as held:
            assert held.file_sha256s == tuple(sorted(sha256(f).hexdigest() for f in _FILES))
            with patch.object(files, "read", side_effect=AssertionError("unauthorised file read")):
                for members in (held.file_sha256s[1:], (*held.file_sha256s, "0" * 64)):
                    altered = replace(held, file_sha256s=members)
                    with pytest.raises(PayloadGrantError):
                        altered.retrieve(_DIGEST)
                    with pytest.raises(PayloadGrantError):
                        altered.accept_import(import_id=held.import_id, destination_id="private", manifest_hash=_COPY)
                with pytest.raises(PayloadLedgerError):
                    replace(service, binding=replace(service.binding, root_id="other"))
        with service.db.connection() as conn:
            assert conn.scalar(select(imports.c.import_id)) is None

    def test_expiry_uses_locked_database_clock(self, share: Share, monkeypatch: pytest.MonkeyPatch) -> None:
        service, grant = share
        end = grant.expires_at - timedelta(minutes=1)
        with pytest.raises(PayloadGrantError):
            service.close(grant, expired=True)
        with pytest.raises(PayloadGrantError), service.hold(grant, expires_at=grant.expires_at + timedelta(microseconds=1)):
            pytest.fail("extended ceiling")
        with service.hold(grant, expires_at=end) as held:
            monkeypatch.setattr(module, "read_landscape_decision_time", lambda conn: end)
            with patch.object(files, "read", side_effect=AssertionError("expired bearer")), pytest.raises(PayloadGrantError):
                held.retrieve(_DIGEST)
            with pytest.raises(PayloadGrantError):
                held.accept_import(import_id=held.import_id, destination_id="private", manifest_hash=_COPY)
            with service.hold(grant, expires_at=grant.expires_at) as last:
                last.require_live()
                monkeypatch.setattr(module, "read_landscape_decision_time", lambda conn: grant.expires_at)
                with pytest.raises(PayloadGrantError):
                    last.require_live()
                with pytest.raises(PayloadGrantError):
                    last.accept_import(import_id=last.import_id, destination_id="private", manifest_hash=_COPY)
                service.close(grant, expired=True)
                service.close(grant, expired=True)
        with service.db.connection() as conn:
            assert conn.execute(select(grants.c.closed_at)).scalar_one().replace(tzinfo=UTC) == grant.expires_at
            assert conn.scalar(select(imports.c.import_id)) is None

    @pytest.mark.parametrize("accepted", [False, True])
    def test_exact_private_copy_decision_survives_expiry(self, share: Share, accepted: bool, monkeypatch: pytest.MonkeyPatch) -> None:
        service, grant = share
        second = _issue(service)
        assert second.grant_id != grant.grant_id and second.grant_hash == grant.grant_hash
        with service.hold(grant, expires_at=grant.expires_at) as held:
            key = {"import_id": held.import_id, "destination_id": "private", "manifest_hash": _COPY}
            with pytest.raises(ImportPending):
                service.resolve_import(grant, **key)
            if accepted:
                with at_owner_commit(service.db, _lost_reply, after=True), pytest.raises(PayloadCommitUnknown):
                    held.accept_import(**key)
            monkeypatch.setattr(module, "read_landscape_decision_time", lambda conn: grant.expires_at)
            receipt = service.resolve_import(grant, **key)
            service.close(grant, expired=True)
            assert service.resolve_import(grant, **key) == receipt
            if accepted:
                assert isinstance(receipt, ImportAcceptance)
                assert receipt.accepted_at < grant.expires_at
                assert receipt == ImportAcceptance(held.import_id, grant.grant_id, "private", _COPY, receipt.accepted_at)
                assert held.accept_import(**key) == receipt
            else:
                assert receipt is None
                with pytest.raises(PayloadGrantError):
                    held.accept_import(**key)
            with pytest.raises(PayloadGrantError):
                service.resolve_import(second, **key)
            for change in ({"import_id": "other"}, {"destination_id": "another"}, {"manifest_hash": "0" * 64}):
                with pytest.raises(PayloadGrantError):
                    service.resolve_import(grant, **(key | change))
        with service.db.connection() as conn:
            row = conn.execute(select(imports)).one()
            assert (row.import_id, row.grant_id, row.accepted, row.destination_id, row.manifest_hash) == (
                held.import_id,
                grant.grant_id,
                accepted,
                "private",
                _COPY,
            )
            observed = set(conn.execute(select(uses).where(uses.c.owner_kind == "IMPORT")))
            expected = {("shares", "IMPORT", held.import_id, "CONTENT", "", digest) for digest in (_DIGEST, *held.file_sha256s)}
            assert observed == (expected if accepted else set())


class TestMembershipSQLite(MembershipCases):
    """Real SQLite commits and private files."""
