"""Durable grant, bounded use and import handoff on real registered roots."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, event, select
from structlog.testing import capture_logs

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import VerifiedMember
from elspeth.contracts.payload_identity import (
    ImportAcceptance,
    PayloadAssociation,
    PayloadAttemptError,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadPinError,
    ShareGrant,
    UsePin,
)
from elspeth.contracts.payload_policy import ReopenPolicy
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadHolderState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as roles
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_imports_table as imports
from elspeth.core.landscape.schema import payload_pin_members_table as members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.payload_ledger import discrepancy, files
from elspeth.core.payload_ledger import grants as module
from elspeth.core.payload_ledger import pins as custody
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, arbitrate
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_transaction
from elspeth.core.payload_ledger.grants import ShareGrants
from elspeth.core.payload_ledger.liveness import LockMode, NestedAcquisitionError
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root
from elspeth.core.payload_ledger.runtime import _ledger

_SNAPSHOT = b'{"id":"snapshot"}'
_DIGEST = sha256(_SNAPSHOT).hexdigest()
_FILES = tuple(f"object-{i}".encode() for i in range(6))
_COPY = sha256(b"verified destination").hexdigest()


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _deadline(db: LandscapeDB) -> datetime:
    with db.connection() as conn:
        return read_landscape_decision_time(conn) + timedelta(minutes=7)


def _issue(service: ShareGrants, *, scope: str = "import", grant_id: str | None = None) -> ShareGrant:
    return service.create(
        grant_id=grant_id or str(uuid4()), scope=scope, expires_at=_deadline(service.db), snapshot=_SNAPSHOT, files=_FILES
    )


def _accounted_grant(service: ShareGrants, holder_id: str) -> ShareGrant:
    """An independently authorized current-schema generation, with its own obligations."""
    with service.db.write_connection() as conn:
        expiry = read_landscape_decision_time(conn) + timedelta(hours=1)
        stage = reserve_holder_on(
            conn,
            service.binding,
            kind=PayloadHolderKind.SHARE,
            holder_id=holder_id,
            owner_id="issuer",
            request_id=uuid4().hex,
            expires_at=expiry,
        )
    ledger = _ledger(service.db, service.binding, stage, service.policy)
    sealed = ledger.acquire(_SNAPSHOT, deadline=service.policy.deadline())
    with durable_transaction(service.db, confirm=lambda c: custody.matches_activation_on(c, activation)) as conn:
        activation = custody.activate_share_on(
            conn,
            service.binding,
            stage,
            scope="import",
            grant_hash=_DIGEST,
            expires_at=expiry,
            publication_id=stable_hash(("share", holder_id, str(stage.holder.generation))),
            operation_id=holder_id,
            owner_table="payload_grants",
            owner_key=holder_id,
            seals=(sealed,),
            associations=(PayloadAssociation("snapshot", _DIGEST, True),),
        )
    return activation.grant


class GrantCases:
    @pytest.fixture
    def service(self, ledger_db: LandscapeDB, tmp_path: Path) -> ShareGrants:
        parent = provision_payload_root(ledger_db, tmp_path / "payloads")
        return ShareGrants(ledger_db, provision_share_root(ledger_db, parent))

    def test_dedicated_same_digest_no_parent_reads_or_accounting(self, service: ShareGrants) -> None:
        parent = provision_payload_root(service.db, service.binding.root.parent)
        parent_service = ShareGrants(service.db, parent)
        parent_grant = _accounted_grant(parent_service, "parent")
        grant = _issue(service)
        assert grant.namespace == "shares" and grant.grant_hash == _DIGEST
        with service.db.connection() as conn:
            assert set(conn.scalars(select(claims.c.namespace).where(claims.c.sha256 == _DIGEST))) == {"parent", "shares"}
            assert set(conn.scalars(select(acquisitions.c.sha256).where(acquisitions.c.namespace == "shares"))) == {
                _DIGEST,
                *(sha256(b).hexdigest() for b in _FILES),
            }
        with service.hold(grant, owner_id="viewer") as held:
            assert held.grant == grant and held.snapshot_sha256 == _DIGEST
            assert held.retrieve(_DIGEST) == _SNAPSHOT
            with (
                patch.object(module, "require_seal_on", side_effect=PayloadAttemptError("invalid seal")),
                pytest.raises(PayloadAttemptError, match="invalid seal"),
            ):
                held.retrieve(_DIGEST)
            for content in _FILES:
                assert held.retrieve(sha256(content).hexdigest()) == content
            with pytest.raises(PayloadPinError):
                held.retrieve("0" * 64)
            with service.db.connection() as conn:
                assert conn.execute(select(pins.c.released_at).where(pins.c.pin_id == held.pin_id)).scalar_one() is None
        with pytest.raises(PayloadPinError):
            held.retrieve(_DIGEST)
        path = service.binding.root / _DIGEST[:2] / _DIGEST
        path.unlink()
        with service.hold(grant, owner_id="other") as missing, pytest.raises(files.MissingPayloadError):
            missing.retrieve(_DIGEST)
        with (
            service.hold(grant, owner_id="subsequent") as blocked,
            patch.object(files, "read_held", side_effect=AssertionError("published seal lost its coverage")),
            pytest.raises(PayloadNotFoundError) as not_found,
        ):
            blocked.retrieve(_DIGEST)
        assert not_found.value.content_hash == _DIGEST
        with pytest.raises(PayloadPinError, match="quarantined"):
            service.remint(grant_id=grant.holder.holder_id, snapshot_sha256=_DIGEST, expires_at=grant.expires_at)
        with parent_service.hold(parent_grant, owner_id="authorized") as reader:
            assert reader.retrieve(_DIGEST) == _SNAPSHOT
        with pytest.raises(PayloadPinError), service.hold(parent_grant, owner_id="different"):
            pytest.fail("a dedicated service read an unrelated parent grant")
        with service.db.connection() as conn:
            assert conn.execute(select(quarantine.c.namespace, quarantine.c.sha256)).one() == ("shares", _DIGEST)
            assert conn.scalar(select(pins.c.pin_id).where(pins.c.released_at.is_(None))) is None
        with pytest.raises(PayloadLedgerError):
            _issue(parent_service)

    def test_a_snapshot_that_is_not_shown_yet_is_refused_now_and_read_later(self, service: ShareGrants) -> None:
        shared = replace(
            service,
            policy=replace(service.policy, reopen_policy=ReopenPolicy(shared=True, max_reopens=1, retry_seconds=0, budget_seconds=1)),
        )
        grant = _issue(shared)
        path = service.binding.root / grant.grant_hash[:2] / grant.grant_hash
        hidden = path.with_name("not-shown-yet")
        with shared.hold(grant, owner_id="viewer") as held:
            path.rename(hidden)
            with pytest.raises(files.PayloadUnavailableError, match=r"has not shown this file yet.* Try again") as refused:
                held.retrieve(held.snapshot_sha256)
            assert refused.value.observation is not None
            with service.db.connection() as conn:
                assert discrepancy.matches_observation_on(conn, service.binding, refused.value.observation)
                assert conn.execute(select(quarantine)).all() == []
            hidden.rename(path)
            assert held.retrieve(held.snapshot_sha256) == _SNAPSHOT

    def test_a_visibility_report_does_not_refuse_a_later_read(self, service: ShareGrants) -> None:
        grant = _issue(service)
        with service.hold(grant, owner_id="viewer") as held:
            with service._transaction() as conn:
                held._require_on(conn)
                seal, member = module._seal_for_read_on(conn, service.binding, held._pin, held.snapshot_sha256)
                observed = files.PayloadObservation(
                    binding=service.binding,
                    sha256=member.sha256,
                    incarnation=member.incarnation,
                    byte_receipt=member.byte_receipt,
                    attempt_id=member.attempt_id,
                    temp_id=None,
                    quarantine_ids=member.quarantine_ids,
                    kind=files.MissKind.VISIBILITY,
                )
                discrepancy.observe_on(conn, service.binding, seal, observed)
            assert held.retrieve(held.snapshot_sha256) == _SNAPSHOT

    def test_remint_reads_under_fresh_pin_and_never_extends_or_reuses_grant(self, service: ShareGrants) -> None:
        grant = _issue(service)
        identity = grant.holder.holder_id
        with patch.object(files, "read_held", wraps=files.read_held) as read:
            assert service.remint(grant_id=identity, snapshot_sha256=_DIGEST, expires_at=grant.expires_at) == grant
            read.assert_called_once()
        for name, digest, expiry in (
            ("absent", _DIGEST, grant.expires_at),
            (identity, "4" * 64, grant.expires_at),
            (identity, _DIGEST, grant.expires_at + timedelta(microseconds=1)),
        ):
            with pytest.raises(PayloadPinError):
                service.remint(grant_id=name, snapshot_sha256=digest, expires_at=expiry)
        service.close(grant)
        service.close(grant)
        with pytest.raises(PayloadPinError):
            service.remint(grant_id=identity, snapshot_sha256=_DIGEST, expires_at=grant.expires_at)
        with pytest.raises(PayloadPinError):
            _issue(service, grant_id=identity)
        new = _issue(service)
        assert new.holder != grant.holder and new.grant_hash == grant.grant_hash
        with pytest.raises(PayloadPinError), service.hold(grant, owner_id="closed"):
            pytest.fail("closed grant reopened")
        with service.hold(new, owner_id="new") as current:
            assert current.retrieve(_DIGEST) == _SNAPSHOT

    def test_share_import_commitment_survives_expiry(self, service: ShareGrants, monkeypatch: pytest.MonkeyPatch) -> None:
        grant = _issue(service)
        with service.hold(grant, owner_id="recipient") as held:
            assert held.retrieve(_DIGEST) == _SNAPSHOT
            identity = held.pin_id
            destination = str(uuid4())
            with pytest.raises(PayloadPinError):
                held.accept_import(import_id="different", destination_id=destination, manifest_hash=_COPY)
            with pytest.raises(PayloadPinError):
                service.resolve_import(grant, import_id=identity, destination_id=destination, manifest_hash=_COPY)
            original = custody.matches_import_on
            observed: list[ImportAcceptance] = []

            def lose_confirmation(conn: Connection, receipt: ImportAcceptance) -> bool:
                assert original(conn, receipt)
                observed.append(receipt)
                return len(observed) == 1

            with patch.object(custody, "matches_import_on", side_effect=lose_confirmation), pytest.raises(PayloadCommitUnknown):
                held.accept_import(import_id=identity, destination_id=destination, manifest_hash=_COPY)
        monkeypatch.setattr(module, "read_landscape_decision_time", lambda _: grant.expires_at)
        monkeypatch.setattr(custody, "read_landscape_decision_time", lambda _: grant.expires_at)
        assert service.cleanup(limit=1) == 1
        assert service.cleanup(limit=1) == 0
        receipt = service.resolve_import(grant, import_id=identity, destination_id=destination, manifest_hash=_COPY)
        assert receipt is not None
        assert observed == [receipt, receipt]
        assert (receipt.pin_id, receipt.import_id, receipt.destination_id, receipt.manifest_hash) == (
            identity,
            identity,
            destination,
            _COPY,
        )
        with pytest.raises(PayloadPinError):
            service.resolve_import(grant, import_id=identity, destination_id="wrong", manifest_hash=_COPY)
        with pytest.raises(PayloadPinError):
            service.resolve_import(grant, import_id=identity, destination_id=destination, manifest_hash="5" * 64)
        with service.db.connection() as conn:
            assert conn.scalars(select(imports.c.import_id)).all() == [identity]
            assert conn.execute(select(grants.c.closed_at)).scalar_one() is not None

    def test_unaccepted_copy_cleanup_requires_exact_committed_release(self, service: ShareGrants) -> None:
        grant = _issue(service)
        destination = str(uuid4())
        with service.hold(grant, owner_id="cancel") as held:
            identity = held.pin_id
            with pytest.raises(PayloadPinError):
                service.resolve_import(grant, import_id=identity, destination_id=destination, manifest_hash=_COPY)
        assert service.resolve_import(grant, import_id=identity, destination_id=destination, manifest_hash=_COPY) is None
        with pytest.raises(PayloadPinError):
            held.accept_import(import_id=identity, destination_id=destination, manifest_hash=_COPY)
        with pytest.raises(PayloadPinError):
            service.resolve_import(replace(grant, grant_hash="0" * 64), import_id=identity, destination_id=destination, manifest_hash=_COPY)
        with service.hold(grant, owner_id="retry") as other, pytest.raises(PayloadPinError):
            other.accept_import(import_id=identity, destination_id=destination, manifest_hash=_COPY)

    def test_wrong_namespace_generation_scope_and_expiry_refuse_before_reads(self, service: ShareGrants) -> None:
        grant = _issue(service, scope="inspect")
        with patch.object(files, "read_held") as read:
            for bad in (
                replace(grant, namespace="parent"),
                replace(grant, holder=replace(grant.holder, generation=grant.holder.generation + 1)),
                replace(grant, scope="import"),
                replace(grant, expires_at=grant.expires_at + timedelta(seconds=1)),
            ):
                with pytest.raises(PayloadPinError), service.hold(bad, owner_id="not-allowed"):
                    pytest.fail("wrong grant issued a pin")
            with service.hold(grant, owner_id="viewer") as held:
                with pytest.raises(PayloadPinError):
                    held.accept_import(import_id=held.pin_id, destination_id=str(uuid4()), manifest_hash=_COPY)
                with service.db.connection(), pytest.raises(NestedAcquisitionError):
                    held.retrieve(_DIGEST)
            read.assert_not_called()
        with service.db.connection() as conn:
            assert conn.scalars(select(imports.c.import_id)).all() == []
            assert len(conn.scalars(select(pins.c.pin_id)).all()) == 1

    def test_snapshot_and_files_have_independent_roles_even_on_identical_bytes(self, service: ShareGrants) -> None:
        grant = service.create(
            grant_id="same", scope="import", snapshot=_SNAPSHOT, files=(_SNAPSHOT, _FILES[0], _FILES[0]), expires_at=_deadline(service.db)
        )
        with service.hold(grant, owner_id="reader") as held:
            assert held.file_sha256s == tuple(sorted((_DIGEST, sha256(_FILES[0]).hexdigest())))
            assert held.snapshot_sha256 == _DIGEST
        with service.db.connection() as conn:
            assert set(conn.execute(select(roles.c.field_name, roles.c.sha256))) == {
                ("snapshot", _DIGEST),
                ("file", _DIGEST),
                ("file", sha256(_FILES[0]).hexdigest()),
            }

    def test_close_during_remint_prevents_use_and_settles_pin(self, service: ShareGrants) -> None:
        grant = _issue(service)
        read = files.read_held

        def close_after_read(binding: PayloadBinding, member: VerifiedMember, *, policy: ReopenPolicy) -> bytes | None:
            result = read(binding, member, policy=policy)
            service.close(grant)
            return result

        with patch.object(files, "read_held", side_effect=close_after_read), pytest.raises(PayloadPinError):
            service.remint(grant_id=grant.holder.holder_id, snapshot_sha256=_DIGEST, expires_at=grant.expires_at)
        with service.db.connection() as conn:
            assert conn.execute(select(grants.c.closed_at)).scalar_one() is not None
            assert conn.execute(select(pins.c.released_at)).scalar_one() is not None

    def test_activation_failure_retires_only_the_failed_reservation(self, service: ShareGrants) -> None:
        prior = _issue(service)
        with patch.object(custody, "activate_share_on", side_effect=PayloadPinError("refused")), pytest.raises(PayloadPinError):
            _issue(service, grant_id="aborted")
        with service.db.connection() as conn:
            assert conn.scalars(select(grants.c.holder_id)).all() == [prior.holder.holder_id]
            row = conn.execute(select(holders.c.state, holders.c.retirement_id).where(holders.c.holder_id == "aborted")).one()
            assert row.state == PayloadHolderState.RETIRED and row.retirement_id is not None
            assert set(conn.scalars(select(claims.c.protection_ended_by).where(claims.c.holder_id == "aborted"))) == {row.retirement_id}
        with service.hold(prior, owner_id="still-held") as held:
            assert held.retrieve(_DIGEST) == _SNAPSHOT

    def test_unknown_activation_stops_until_exact_event_resolves(self, service: ShareGrants) -> None:
        expiry = _deadline(service.db)
        with patch.object(custody, "matches_activation_on", return_value=False), pytest.raises(PayloadCommitUnknown):
            service.create(grant_id="uncertain", scope="inspect", snapshot=_SNAPSHOT, files=(), expires_at=expiry)
        with service.db.connection() as conn:
            assert conn.execute(select(holders.c.state)).scalar_one() == PayloadHolderState.ACTIVE
            assert conn.execute(select(grants.c.closed_at)).scalar_one() is None
        grant = service.remint(grant_id="uncertain", snapshot_sha256=_DIGEST, expires_at=expiry)
        assert grant.scope == "inspect" and grant.expires_at == expiry
        with service.hold(grant, owner_id="recovered") as held:
            assert held.file_sha256s == ()

    def test_deadline_cannot_release_pins_before_bounded_cleanup(self, service: ShareGrants, monkeypatch: pytest.MonkeyPatch) -> None:
        grant = _issue(service)
        with service.db.write_connection() as conn:
            reserve_holder_on(
                conn,
                service.binding,
                kind=PayloadHolderKind.SHARE,
                holder_id="stale",
                owner_id="abandoned",
                request_id="another",
                expires_at=grant.expires_at,
            )
        # Short enough that the end can move and still lie before the end of the grant.
        monkeypatch.setattr(module, "_PIN_DURATION", timedelta(minutes=1))
        with service.hold(grant, owner_id="worker") as held:

            def reach_the_end() -> datetime:
                with service.db.connection() as conn:
                    end = conn.execute(select(pins.c.expires_at)).scalar_one().replace(tzinfo=UTC)
                for source in (module, custody):
                    monkeypatch.setattr(source, "read_landscape_decision_time", lambda _: end)
                return end

            # At its end the pin is still held, so a reader that goes on moves the end, and cleanup leaves the pin alone.
            first = reach_the_end()
            held.retrieve(_DIGEST)
            assert service.cleanup(limit=1) == 0
            deadline = reach_the_end()
            assert first < deadline < grant.expires_at
            with service.db.connection() as conn:
                assert set(conn.scalars(select(members.c.released_at))) == {None}
            assert service.cleanup(limit=1) == 1
            with pytest.raises(PayloadPinError):
                held.retrieve(_DIGEST)
            with service.db.connection() as conn:
                assert {v.replace(tzinfo=UTC) for v in conn.scalars(select(members.c.released_at))} == {deadline}
                assert conn.execute(select(grants.c.closed_at)).scalar_one() is None
        monkeypatch.setattr(module, "read_landscape_decision_time", lambda _: grant.expires_at)
        monkeypatch.setattr(custody, "read_landscape_decision_time", lambda _: grant.expires_at)
        with pytest.raises(PayloadPinError), service.hold(grant, owner_id="late"):
            pytest.fail("expired grant admitted a pin")
        assert service.cleanup(limit=1) == 1
        with service.db.connection() as conn:
            assert conn.execute(select(holders.c.state).where(holders.c.holder_id == "stale")).scalar_one() == PayloadHolderState.STAGING
        assert service.cleanup(limit=1) == 1
        assert service.cleanup(limit=1) == 0
        with service.db.connection() as conn:
            assert set(conn.scalars(select(holders.c.state))) == {PayloadHolderState.RETIRED}
            assert set(conn.scalars(select(claims.c.retirement_id))) == {None}

    @pytest.mark.parametrize("damage", ["pin", "grant", "stage"])
    def test_one_damaged_decision_does_not_stop_the_expiry_of_others(
        self, service: ShareGrants, monkeypatch: pytest.MonkeyPatch, damage: str
    ) -> None:
        damaged, sound = _issue(service), _issue(service)
        with service.db.write_connection() as conn:
            for name in ("damaged-stage", "sound-stage"):
                reserve_holder_on(
                    conn,
                    service.binding,
                    kind=PayloadHolderKind.SHARE,
                    holder_id=name,
                    owner_id="abandoned",
                    request_id=name,
                    expires_at=damaged.expires_at,
                )
        with service.hold(damaged, owner_id="damaged") as first, service.hold(sound, owner_id="sound") as second:
            identity = {"pin": first.pin_id, "grant": damaged.holder.holder_id, "stage": "damaged-stage"}[damage]
            if damage == "grant":
                # The holder was retired without its grant.
                with service.db.write_connection() as conn:
                    conn.execute(
                        holders.update()
                        .where(holders.c.holder_id == identity)
                        .values(state=PayloadHolderState.RETIRED, retired_at=damaged.expires_at, retirement_id="0" * 64)
                    )
            late = max(damaged.expires_at, sound.expires_at)
            monkeypatch.setattr(module, "read_landscape_decision_time", lambda _: late)
            monkeypatch.setattr(custody, "read_landscape_decision_time", lambda _: late)
            if damage == "pin":
                load = module.pins.load_pin_on

                def refuse_pin(conn: Connection, binding: PayloadBinding, pin_id: str) -> UsePin:
                    if pin_id == identity:
                        raise PayloadPinError("Expected one exact share pin")
                    return load(conn, binding, pin_id)

                monkeypatch.setattr(module.pins, "load_pin_on", refuse_pin)
            elif damage == "stage":
                original = module.retire_staging_on

                def refuse_damaged(conn: Connection, binding: PayloadBinding, stage: PayloadAuthority, *, retirement_id: str) -> None:
                    if stage.holder.holder_id == identity:
                        raise PayloadAttemptError("Incomplete payload attempt retirement")
                    original(conn, binding, stage, retirement_id=retirement_id)

                monkeypatch.setattr(module, "retire_staging_on", refuse_damaged)
            with capture_logs() as logs:
                # Two pins, two grants and two stages have expired; one of the six is damaged.
                assert service.cleanup(limit=10) == 5
            assert [(entry["event"], entry["decision"], entry["identifier"], entry["log_level"]) for entry in logs] == [
                ("share_expiry_refused", damage, identity, "error")
            ]
            with service.db.connection() as conn:
                assert conn.scalar(select(pins.c.released_at).where(pins.c.pin_id == second.pin_id)) is not None
                assert (conn.scalar(select(pins.c.released_at).where(pins.c.pin_id == first.pin_id)) is None) is (damage == "pin")
                closed = dict(conn.execute(select(grants.c.holder_id, grants.c.closed_at)).tuples().all())
                assert closed[sound.holder.holder_id] is not None
                assert (closed[damaged.holder.holder_id] is None) is (damage == "grant")
                state = dict(conn.execute(select(holders.c.holder_id, holders.c.state)).tuples().all())
                assert state["sound-stage"] == PayloadHolderState.RETIRED
                assert (state["damaged-stage"] == PayloadHolderState.STAGING) is (damage == "stage")

    def test_a_refused_transaction_still_stops_the_expiry_of_shares(self, service: ShareGrants, monkeypatch: pytest.MonkeyPatch) -> None:
        """Contention is a fault of the whole pass, never of one decision."""
        grant = _issue(service)
        monkeypatch.setattr(module, "read_landscape_decision_time", lambda _: grant.expires_at)
        with (
            patch.object(custody, "expire_grant_on", side_effect=PayloadContentionError("busy")),
            pytest.raises(PayloadContentionError),
        ):
            service.cleanup(limit=1)

    def test_exact_import_and_expiry_survive_generation_reissue_but_ambiguous_remint_refuses(
        self, service: ShareGrants, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = _issue(service)
        with service.hold(original, owner_id="recipient") as held:
            receipt = held.accept_import(import_id=held.pin_id, destination_id="copy", manifest_hash=_COPY)
        service.close(original)
        successor = _accounted_grant(service, original.holder.holder_id)
        assert successor.holder.generation == original.holder.generation + 1
        with pytest.raises(PayloadPinError):
            service.remint(grant_id=successor.holder.holder_id, snapshot_sha256=_DIGEST, expires_at=successor.expires_at)
        assert service.resolve_import(original, import_id=held.pin_id, destination_id="copy", manifest_hash=_COPY) == receipt
        with pytest.raises(PayloadPinError):
            service.resolve_import(successor, import_id=held.pin_id, destination_id="copy", manifest_hash=_COPY)
        monkeypatch.setattr(module, "read_landscape_decision_time", lambda _: successor.expires_at)
        monkeypatch.setattr(custody, "read_landscape_decision_time", lambda _: successor.expires_at)
        assert service.cleanup(limit=1) == 1
        assert service.resolve_import(original, import_id=held.pin_id, destination_id="copy", manifest_hash=_COPY) == receipt

    def test_nested_grant_admission_refuses_before_checkout(self, service: ShareGrants) -> None:
        expiry = _deadline(service.db)
        observed: list[bool] = []

        def checkout(connection: object, record: object, proxy: object) -> None:
            observed.append(True)

        with arbitrate(service.db, service.binding, LockMode.SHARED, limits=service.policy.limits, deadline=service.policy.deadline()):
            event.listen(service.db.engine, "checkout", checkout)
            try:
                with pytest.raises(NestedAcquisitionError):
                    service.create(grant_id="nested", scope="inspect", expires_at=expiry, snapshot=_SNAPSHOT, files=())
                assert not observed
                with service.db.connection() as conn:
                    assert conn.scalar(select(holders.c.holder_id)) is None
                assert observed
            finally:
                event.remove(service.db.engine, "checkout", checkout)


class TestSQLiteGrants(GrantCases):
    """Issue, use and retire grants against a file-backed SQLite database."""
