"""Exact source/share protection and independent import handoff on both dialects."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Connection, select
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.payload_admission import ClaimRequest, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    ImportAcceptance,
    PayloadAssociation,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PinMember,
    ShareGrant,
    UsePin,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadHolderState, payload_pins_table
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.payload_ledger import pins
from elspeth.core.payload_ledger.attempts import claim_on, seal_on
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.helpers.payload_pins import issue_source_pin_on

X = "a" * 64
Y = "b" * 64


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _seal(db: LandscapeDB, binding: PayloadBinding, authority: PayloadAuthority) -> SealedAttempt:
    with db.write_connection() as conn:
        pending = claim_on(conn, binding, authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True), ClaimRequest(Y, True)))
    with db.write_connection() as conn:
        return seal_on(
            conn,
            binding,
            pending,
            verified=tuple(VerifiedMember.for_attempt(pending, member, byte_receipt="durable") for member in pending.members),
        )


@dataclass(frozen=True)
class Share:
    db: LandscapeDB
    binding: PayloadBinding
    authority: PayloadAuthority
    sealed: SealedAttempt
    deadline: datetime

    def activate(self, conn: Connection, *, partial: bool = False, publication_id: str = "share-publication") -> pins.GrantActivation:
        return pins.activate_share_on(
            conn,
            self.binding,
            self.authority,
            scope="review",
            grant_hash="c" * 64,
            expires_at=self.deadline,
            publication_id=publication_id,
            operation_id="publish",
            owner_table="payload_grants",
            owner_key="grant",
            seals=(self.sealed,),
            associations=(PayloadAssociation("snapshot", X, True),)
            if partial
            else (
                PayloadAssociation("snapshot", X, True),
                PayloadAssociation("attachment", Y, True),
            ),
        )

    def issue(self, conn: Connection, grant: ShareGrant, *, pin_id: str = "pin", duration: timedelta = timedelta(minutes=1)) -> UsePin:
        return pins.issue_share_pin_on(conn, self.binding, grant, pin_id=pin_id, owner_id="importer", duration=duration)


def make_share(ledger_db: LandscapeDB, tmp_path: Path) -> Share:
    binding = provision_payload_root(ledger_db, tmp_path / "payloads")
    with ledger_db.write_connection() as conn:
        deadline = read_landscape_decision_time(conn) + timedelta(hours=1)
        authority = reserve_holder_on(
            conn, binding, kind=PayloadHolderKind.SHARE, holder_id="grant", owner_id="issuer", request_id="request", expires_at=deadline
        )
    return Share(ledger_db, binding, authority, _seal(ledger_db, binding, authority), deadline - timedelta(minutes=5))


def _freeze(conn: Connection, binding: PayloadBinding, sha256: str, incarnation: int) -> None:
    from elspeth.core.landscape.schema import payload_members_table, payload_work_table

    now = read_landscape_decision_time(conn)
    work_id = uuid4().hex
    conn.execute(
        payload_work_table.insert().values(
            work_id=work_id,
            namespace=binding.namespace,
            kind="PURGE",
            seed_sha256=sha256,
            seed_incarnation=incarnation,
            revision=1,
            topology_revision=0,
            state="FROZEN",
            planner_id="planner",
            created_at=now,
            cutoff=now,
            member_count=1,
        )
    )
    conn.execute(
        payload_members_table.insert().values(
            work_id=work_id, namespace=binding.namespace, sha256=sha256, incarnation=incarnation, state="FROZEN", discovery_ordinal=0
        )
    )


@pytest.fixture
def skip_member(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_member BEFORE INSERT ON payload_pin_members WHEN NEW.sha256 LIKE 'b%' BEGIN SELECT RAISE(IGNORE); END"
        )


class PinCases:
    @pytest.fixture
    def share(self, ledger_db: LandscapeDB, tmp_path: Path) -> Share:
        return make_share(ledger_db, tmp_path)

    def test_pin_member_omission_rolls_back_head_and_first_member(
        self, share: Share, skip_member: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.core.landscape.schema import payload_pin_members_table

        monkeypatch.setattr(pins, "_PAGE", 1)
        with share.db.write_connection() as conn:
            grant = share.activate(conn).grant
            with pytest.raises(PayloadLedgerError):
                share.issue(conn, grant)
            assert conn.scalar(select(payload_pins_table.c.pin_id)) is None
            assert conn.scalar(select(payload_pin_members_table.c.sha256)) is None

    def test_freeze_blocks_grant_remint_and_derived_pins_at_exact_incarnation(self, share: Share) -> None:
        with share.db.write_connection() as conn:
            with conn.begin_nested() as savepoint:
                _freeze(conn, share.binding, Y, 1)
                with pytest.raises(PayloadLedgerError):
                    share.activate(conn)
                assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING
                savepoint.rollback()
            _freeze(conn, share.binding, Y, 2)
            grant = share.activate(conn).grant
            pins.require_grant_on(conn, share.binding, grant)
            pin = share.issue(conn, grant)
            pins.require_share_pin_on(conn, share.binding, grant, pin, owner_id=pin.owner_id)
            with pytest.raises(PayloadLedgerError):
                pins.require_share_pin_on(conn, share.binding, grant, pin, owner_id="wrong")
            _freeze(conn, share.binding, Y, 1)
            with pytest.raises(PayloadLedgerError):
                pins.require_grant_on(conn, share.binding, grant)
            with pytest.raises(PayloadLedgerError):
                share.issue(conn, grant, pin_id="second")
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, pin)
            pins.release_pin_on(conn, share.binding, pin)
            pins.close_grant_on(conn, share.binding, grant, retirement_id="retire")

    def test_source_pin_tracks_only_exact_published_members_until_run_mark(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
        from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
        from elspeth.core.landscape.schema import runs_table
        from elspeth.core.payload_ledger.admission import admit_run_on, resolve_run_authority_on
        from elspeth.core.payload_ledger.publication import publish_on
        from tests.unit.core.payload_ledger.test_admission import _RUN, _header, _reserve, _seat

        request = _reserve(ledger_db, tmp_path)
        binding = request.binding
        coordination = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=request, permit=None) as created:
            _header(conn, created, permit=None)
            token = _seat(conn, coordination)
        with ledger_db.write_connection() as conn:
            source = resolve_run_authority_on(conn, binding, token=token)
            target = reserve_holder_on(
                conn,
                binding,
                kind=PayloadHolderKind.RUN,
                holder_id="consumer",
                owner_id="copier",
                request_id="replay",
                expires_at=read_landscape_decision_time(conn) + timedelta(minutes=5),
            )
        sealed = _seal(ledger_db, binding, source)
        member = PinMember(X, 1, sealed.attempt_id)

        def issue(conn: Connection, selected: PinMember, *, pin_id: str = "inherit") -> UsePin:
            return issue_source_pin_on(
                conn,
                binding,
                source=source.holder,
                members=(selected,),
                pin_id=pin_id,
                owner_id=target.reservation_id,
                duration=timedelta(seconds=60),
            )

        with ledger_db.write_connection() as conn, pytest.raises(PayloadLedgerError):
            issue(conn, member)
        with fenced_leader_transaction(
            ledger_db.engine, token=token, verb="publish", window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
        ) as conn:
            publish_on(
                conn,
                binding,
                source,
                publication_id="snapshot",
                operation_id="publish",
                owner_table="rows",
                owner_key="key",
                seals=(sealed,),
                associations=(PayloadAssociation("snapshot", X, True), PayloadAssociation("attachment", Y, True)),
                source_load=None,
            )
        with ledger_db.write_connection() as conn:
            for other in (replace(member, incarnation=2), replace(member, attempt_id=uuid4().hex)):
                # A payload that was never acquired: the database refuses the row.
                with pytest.raises(IntegrityError):
                    issue(conn, other)
            with conn.begin_nested() as savepoint:
                _freeze(conn, binding, member.sha256, member.incarnation)
                with pytest.raises(PayloadLedgerError):
                    issue(conn, member)
                savepoint.rollback()
            pin = issue(conn, member)
        with ledger_db.write_connection() as conn:
            pins.lock_source_and_target_on(conn, binding, pin, target=target.holder)
            pins.require_source_pin_on(conn, binding, pin, owner_id=target.reservation_id)
            with pytest.raises(PayloadLedgerError):
                pins.require_source_pin_on(conn, binding, pin, owner_id="other")
            with pytest.raises(PayloadLedgerError):
                pins.require_source_pin_on(
                    conn, binding, replace(pin, members=(replace(member, sha256=Y),)), owner_id=target.reservation_id
                )
            # Model a terminal decision between copy pages.
            conn.execute(
                runs_table.update().where(runs_table.c.run_id == _RUN).values(payloads_purged_at=read_landscape_decision_time(conn))
            )
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadLedgerError):
                pins.require_source_pin_on(conn, binding, pin, owner_id=target.reservation_id)
            with pytest.raises(PayloadLedgerError):
                issue(conn, member, pin_id="late")
            pins.release_pin_on(conn, binding, pin)

    def test_grant_and_publication_rollback_together_then_commit_once(self, share: Share) -> None:
        from elspeth.core.landscape.schema import payload_grants_table, payload_publications_table

        with share.db.write_connection() as conn:
            with pytest.raises(PayloadLedgerError):
                share.activate(conn, partial=True)
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING
            assert conn.scalar(select(payload_grants_table.c.holder_id)) is None
            assert conn.scalar(select(payload_publications_table.c.publication_id)) is None
        with durable_transaction(share.db, confirm=lambda c: pins.matches_activation_on(c, activation)) as conn:
            activation = share.activate(conn)
        with share.db.write_connection() as conn:
            assert share.activate(conn) == activation
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.ACTIVE
            assert conn.scalars(select(payload_grants_table.c.holder_id)).all() == ["grant"]
            assert conn.scalars(select(payload_publications_table.c.publication_id)).all() == ["share-publication"]
            assert activation.grant.expires_at == share.deadline
            assert not pins.matches_activation_on(conn, replace(activation, grant=replace(activation.grant, scope="other")))
            assert not pins.matches_activation_on(conn, replace(activation, publication=replace(activation.publication, owner_key="other")))

    def test_activation_requires_exact_live_staging_evidence(self, share: Share) -> None:
        with share.db.write_connection() as conn:
            for wrong in (
                replace(share, authority=replace(share.authority, worker_id="other")),
                replace(share, sealed=replace(share.sealed, attempt_id=uuid4().hex)),
                replace(share, deadline=share.deadline + timedelta(days=1)),
                replace(share, deadline=read_landscape_decision_time(conn)),
                replace(share, deadline=share.deadline.replace(tzinfo=None)),
            ):
                with pytest.raises(PayloadLedgerError):
                    wrong.activate(conn)
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING
            share.activate(conn)
            with pytest.raises(PayloadLedgerError):
                replace(share, deadline=share.deadline - timedelta(seconds=1)).activate(conn)

    def test_pending_sibling_blocks_activation(self, share: Share) -> None:
        with share.db.write_connection() as conn:
            claim_on(conn, share.binding, share.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
            with pytest.raises(PayloadLedgerError):
                share.activate(conn)
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING

    def test_equal_digests_do_not_transfer_a_pin_to_a_reissued_grant(self, share: Share) -> None:
        with share.db.write_connection() as conn:
            first = share.activate(conn).grant
            previous = share.issue(conn, first)
            pins.close_grant_on(conn, share.binding, first, retirement_id="close")
        with share.db.write_connection() as conn:
            successor = reserve_holder_on(
                conn,
                share.binding,
                kind=PayloadHolderKind.SHARE,
                holder_id=first.holder.holder_id,
                owner_id="issuer",
                request_id="reissue",
                expires_at=share.deadline,
            )
        second = replace(share, authority=successor, sealed=_seal(share.db, share.binding, successor))
        with share.db.write_connection() as conn:
            grant = second.activate(conn, publication_id="next").grant
            assert grant.holder.generation == first.holder.generation + 1
            with pytest.raises(PayloadLedgerError):
                second.issue(conn, grant)
            pin = second.issue(conn, grant, pin_id="next")
            with pytest.raises(PayloadLedgerError):
                _accept(conn, second, grant, previous)
            pins.release_pin_on(conn, share.binding, previous)
            assert pins.matches_pin_on(conn, pin)
            assert _accept(conn, second, grant, pin).pin_id == pin.pin_id

    def test_pin_release_and_grant_closure_need_exact_commit_receipts(self, share: Share) -> None:
        with share.db.write_connection() as conn:
            grant = share.activate(conn).grant
            pin = share.issue(conn, grant)
            assert not pins.matches_close_on(conn, grant, retirement_id="closed")
            assert not pins.matches_release_on(conn, pin)
        with durable_transaction(share.db, confirm=lambda c: pins.matches_release_on(c, pin)) as conn:
            pins.release_pin_on(conn, share.binding, pin)
        with durable_transaction(share.db, confirm=lambda c: pins.matches_close_on(c, grant, retirement_id="closed")) as conn:
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, pin)
            pins.close_grant_on(conn, share.binding, grant, retirement_id="closed")
        with share.db.read_only_connection() as conn:
            assert not pins.matches_release_on(conn, replace(pin, owner_id="other"))
            assert not pins.matches_close_on(conn, grant, retirement_id="other")
            with pytest.raises(PayloadLedgerError):
                share.issue(conn, grant)

    def test_missing_or_staging_identity_does_not_confirm_retirement(self, share: Share) -> None:
        grant = ShareGrant(share.binding.namespace, share.authority.holder, "review", "c" * 64, share.deadline)
        with share.db.read_only_connection() as conn:
            now = read_landscape_decision_time(conn)
            pin = UsePin(
                "pin",
                share.binding.namespace,
                share.authority.holder,
                "reader",
                now,
                now + timedelta(minutes=1),
                tuple(PinMember(m.sha256, m.incarnation, m.attempt_id) for m in share.sealed.members),
            )
            assert not pins.matches_pin_on(conn, pin)
            assert not pins.matches_close_on(conn, grant, retirement_id="closed")
            assert not pins.matches_release_on(conn, pin)

    def test_pin_requires_complete_grant_and_binding_evidence(self, share: Share, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(pins, "_PAGE", 1)
        with share.db.write_connection() as conn:
            grant = share.activate(conn).grant
            for other in (
                replace(grant, holder=replace(grant.holder, generation=grant.holder.generation + 1)),
                replace(grant, scope="other"),
                replace(grant, grant_hash="3" * 64),
                replace(grant, expires_at=share.deadline - timedelta(seconds=2)),
                replace(grant, namespace="other"),
            ):
                with pytest.raises(PayloadLedgerError):
                    share.issue(conn, other)
            with pytest.raises(PayloadLedgerError):
                replace(share, binding=replace(share.binding, root_id="other")).issue(conn, grant)
            for duration in (timedelta(), -timedelta(minutes=1), timedelta(seconds=301)):
                with pytest.raises(PayloadLedgerError):
                    share.issue(conn, grant, duration=duration)
        with durable_transaction(share.db, confirm=lambda c: pins.matches_pin_on(c, pin)) as conn:
            pin = share.issue(conn, grant)
        assert pin.members == tuple(PinMember(m.sha256, m.incarnation, m.attempt_id) for m in share.sealed.members)
        assert pin.expires_at == pin.issued_at + timedelta(minutes=1)
        with share.db.write_connection() as conn:
            assert share.issue(conn, grant) == pin
            with pytest.raises(PayloadLedgerError):
                share.issue(conn, grant, duration=timedelta(minutes=2))
            with pytest.raises(PayloadLedgerError):
                pins.require_source_pin_on(conn, share.binding, pin, owner_id=pin.owner_id)
            for other_pin in (
                replace(pin, owner_id="other"),
                replace(pin, members=pin.members[:1]),
                replace(pin, members=(replace(pin.members[0], incarnation=2), pin.members[1])),
                replace(pin, members=(replace(pin.members[0], attempt_id=uuid4().hex), pin.members[1])),
            ):
                assert not pins.matches_pin_on(conn, other_pin)
                with pytest.raises(PayloadLedgerError):
                    pins.release_pin_on(conn, share.binding, other_pin)
            assert pins.matches_pin_on(conn, pin)
            pins.release_pin_on(conn, share.binding, pin)
            pins.release_pin_on(conn, share.binding, pin)
            assert not pins.matches_pin_on(conn, pin)
            with pytest.raises(PayloadLedgerError):
                share.issue(conn, grant)

    def test_expiry_uses_locked_database_clock_and_committed_disposition(self, share: Share, monkeypatch: pytest.MonkeyPatch) -> None:
        with share.db.write_connection() as conn:
            grant = share.activate(conn).grant
            pin = share.issue(conn, grant)
            with pytest.raises(PayloadLedgerError):
                pins.expire_pin_on(conn, share.binding, pin)
            with pytest.raises(PayloadLedgerError):
                pins.expire_grant_on(conn, share.binding, grant, retirement_id="expiry")
        with share.db.write_connection() as conn:
            monkeypatch.setattr(pins, "read_landscape_decision_time", lambda _: pin.expires_at)
            # The end has passed and nobody released the pin, so its owner goes on and moves the end.
            pins.require_share_pin_on(conn, share.binding, grant, pin, owner_id=pin.owner_id)
            with pytest.raises(PayloadLedgerError, match="cannot be settled yet"):
                pins.expire_pin_on(conn, share.binding, pin)
            assert pins.matches_pin_on(conn, pin)
            moved = conn.scalars(select(payload_pins_table.c.expires_at)).one().replace(tzinfo=UTC)
            assert pin.expires_at < moved <= grant.expires_at
            monkeypatch.setattr(pins, "read_landscape_decision_time", lambda _: moved)
            pins.expire_pin_on(conn, share.binding, pin)
            assert not pins.matches_pin_on(conn, pin)
            with pytest.raises(PayloadLedgerError):
                pins.require_share_pin_on(conn, share.binding, grant, pin, owner_id=pin.owner_id)
            close = grant.expires_at - timedelta(seconds=1)
            monkeypatch.setattr(pins, "read_landscape_decision_time", lambda _: close)
            last = share.issue(conn, grant, pin_id="last")
            assert last.expires_at == grant.expires_at
            monkeypatch.setattr(pins, "read_landscape_decision_time", lambda _: grant.expires_at)
            with pytest.raises(PayloadLedgerError):
                share.issue(conn, grant, pin_id="late")
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, last)
            pins.expire_grant_on(conn, share.binding, grant, retirement_id="expiry")
            pins.expire_grant_on(conn, share.binding, grant, retirement_id="expiry")
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.RETIRED
            assert pins.matches_pin_on(conn, last)
            pins.expire_pin_on(conn, share.binding, last)

    def test_historical_receipt_outside_held_interval_cannot_prove_acceptance(self, share: Share) -> None:
        from elspeth.core.landscape.schema import payload_imports_table

        with share.db.write_connection() as conn:
            grant = share.activate(conn).grant
            pin = share.issue(conn, grant)
            # Simulate contradictory evidence. An immutable FK alone does not
            # prove that the handoff happened while this use was admitted.
            conn.execute(
                payload_imports_table.insert().values(
                    import_id="import", pin_id=pin.pin_id, destination_id="copy", manifest_hash="d" * 64, accepted_at=pin.expires_at
                )
            )
        with share.db.write_connection() as conn:
            receipt = ImportAcceptance("import", pin.pin_id, "copy", "d" * 64, pin.expires_at)
            assert not pins.matches_import_on(conn, receipt)
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, pin)

    def test_share_import_commitment_survives_expiry(self, share: Share, monkeypatch: pytest.MonkeyPatch) -> None:
        with share.db.write_connection() as conn:
            activation = share.activate(conn)
            grant = activation.grant
            pin = share.issue(conn, grant)
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, replace(pin, owner_id="other"))
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, replace(grant, scope="wrong"), pin)
        with durable_transaction(share.db, confirm=lambda c: pins.matches_import_on(c, receipt)) as conn:
            receipt = _accept(conn, share, grant, pin)
        with share.db.write_connection() as conn:
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, pin, import_id="different")
            pins.close_grant_on(conn, share.binding, grant, retirement_id="close")
            assert pins.matches_pin_on(conn, pin)
            assert not pins.matches_activation_on(conn, activation)
            with pytest.raises(PayloadLedgerError):
                pins.close_grant_on(conn, share.binding, grant, retirement_id="different")
            with pytest.raises(PayloadLedgerError):
                share.issue(conn, grant, pin_id="second")
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, pin, import_id="second", destination_id="other")
            pins.release_pin_on(conn, share.binding, pin)
        with share.db.write_connection() as conn:
            monkeypatch.setattr(pins, "read_landscape_decision_time", lambda _: grant.expires_at)
            assert _accept(conn, share, grant, pin) == receipt
            assert pins.matches_import_on(conn, receipt)
            assert not pins.matches_import_on(conn, replace(receipt, manifest_hash="4" * 64))
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, pin, destination_id="other")
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, grant, pin, manifest_hash="4" * 64)
            with pytest.raises(PayloadLedgerError):
                _accept(conn, share, replace(grant, grant_hash="7" * 64), pin)


def _accept(
    conn: Connection,
    share: Share,
    grant: ShareGrant,
    pin: UsePin,
    *,
    import_id: str = "import",
    destination_id: str = "copy",
    manifest_hash: str = "d" * 64,
) -> ImportAcceptance:
    return pins.accept_import_on(
        conn, share.binding, grant, pin, import_id=import_id, destination_id=destination_id, manifest_hash=manifest_hash
    )


class TestPinsSQLite(PinCases):
    pass
