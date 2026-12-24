"""Replay and verify rely on exact, committed source ledger evidence before preflight."""

from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Connection, select
from sqlalchemy.exc import IntegrityError

from elspeth.contracts import payload_identity
from elspeth.contracts.enums import RunMode, RunStatus
from elspeth.contracts.payload_admission import AuditOnlyAdmission, RunPayloadAdmission
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadLedgerError,
    PinMember,
    UsePin,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import payload_associations_table as roles
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import authority, inheritance
from elspeth.core.payload_ledger import pins as pin_service
from elspeth.core.payload_ledger.admission import resolve_run_authority_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.inheritance import prepare_source_pin, release_source_pin
from elspeth.core.payload_ledger.pins import matches_pin_on, matches_release_on, require_source_pin_on
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from tests.fixtures.landscape import leader_token_for, make_factory
from tests.unit.core.payload_ledger.test_admission import _reserve, _seal
from tests.unit.core.payload_ledger.test_pins import _freeze
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_retirement import _finish, _writer

_X = "a" * 64
_Y = "b" * 64


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _source(db: LandscapeDB, path: Path, *, name: str = "origin", empty: bool = False) -> _Writer:
    admission = _reserve(db, path, run_id=name)
    fields = ()
    if not empty:
        admission = replace(admission, sealed=(_seal(db, admission, "a"),))
        fields = (PayloadAssociation("source_only", _X, False),)
    make_factory(db).run_lifecycle.begin_run({}, "v1", run_id=name, payload_admission=admission, payload_associations=fields)
    token = leader_token_for(db, name)
    with fenced_leader_transaction(db.engine, token=token, window_seconds=80, verb="publish") as conn:
        authority = resolve_run_authority_on(conn, admission.binding, token=token)
    return _Writer(db, admission.binding, authority)


def _mark(conn: Connection) -> None:
    changed = conn.execute(runs.update().where(runs.c.run_id == "origin").values(payloads_purged_at=read_landscape_decision_time(conn)))
    assert changed.rowcount == 1


def _pinned(db: LandscapeDB, path: Path) -> tuple[RunPayloadAdmission, UsePin]:
    writer = _source(db, path, empty=True)
    keys = tuple(c * 64 for c in "abcdef")
    seal = writer.seal(*keys)
    with writer.transaction() as conn:
        writer.publish(conn, (seal,), tuple(PayloadAssociation("output", key, True) for key in keys))
    _finish(writer)
    target = _reserve(db, path)
    pin = prepare_source_pin(db, admission=target, source_run_id="origin", mode=RunMode.REPLAY)
    assert pin is not None
    return target, pin


class InheritanceCases:
    def test_advisory_source_check_is_read_only_and_rechecked_at_preparation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _finish(_source(ledger_db, tmp_path))
        target = _reserve(ledger_db, tmp_path)
        inheritance.check_source_payloads(ledger_db, binding=target.binding, source_run_id="origin")
        with pytest.raises(PayloadLedgerError):
            inheritance.check_source_payloads(ledger_db, binding=replace(target.binding, root_id="other"), source_run_id="origin")
        with ledger_db.write_connection() as conn:
            assert conn.scalar(select(pins.c.pin_id)) is None
            _mark(conn)
        with pytest.raises(PayloadLedgerError):
            inheritance.check_source_payloads(ledger_db, binding=target.binding, source_run_id="origin")
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.VERIFY)

    def test_one_page_requires_exact_contiguous_members_and_a_live_header(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target, pin = _pinned(ledger_db, tmp_path)
        page = pin.members[2:4]
        changed = replace(pin, members=(*pin.members[:-1], replace(pin.members[-1], attempt_id="0" * 32)))
        assert changed.manifest_hash != pin.manifest_hash

        def forbid_manifest_rehash(value: object) -> str:
            pytest.fail("A page check must not recompute the complete manifest")

        with ledger_db.write_connection() as conn, monkeypatch.context() as patch:
            patch.setattr(payload_identity, "stable_hash", forbid_manifest_rehash)
            patch.setattr(pin_service, "_PAGE", len(page))
            pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id=pin.owner_id, page=page)
            for wrong in ((), pin.members, tuple(reversed(page)), pin.members[1:5:2], (replace(page[0], incarnation=99),)):
                with pytest.raises(PayloadLedgerError):
                    pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id=pin.owner_id, page=wrong)
            # Single uses name members from anywhere in the pin, and nothing that is not in it.
            single, foreign = pin.members[1:5:3], (pin.members[0], replace(pin.members[4], incarnation=99))
            pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id=pin.owner_id, page=single, contiguous=False)
            for wrong in ((), pin.members, foreign):
                with pytest.raises(PayloadLedgerError):
                    pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id=pin.owner_id, page=wrong, contiguous=False)
            with pytest.raises(PayloadLedgerError):
                pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id="different", page=page)
            with pytest.raises(PayloadLedgerError):
                pin_service.require_source_pin_page_on(conn, target.binding, changed, owner_id=pin.owner_id, page=page)
            # The page above renewed the pin, so its stored end is later than the one it was issued with.
            end = conn.scalar(select(pins.c.expires_at).where(pins.c.pin_id == pin.pin_id))
            assert end is not None
            end = authority._utc(end)
            assert end > pin.expires_at
            patch.setattr(pin_service, "read_landscape_decision_time", lambda _: end)
            # The end has passed and nobody released the pin, so its owner moves the end on.
            pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id=pin.owner_id, page=page)
            later = conn.scalar(select(pins.c.expires_at).where(pins.c.pin_id == pin.pin_id))
            assert later is not None and authority._utc(later) == end + (pin.expires_at - pin.issued_at)

        with ledger_db.write_connection() as conn:
            _freeze(conn, target.binding, pin.members[0].sha256, pin.members[0].incarnation)
            pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id=pin.owner_id, page=page)
            with pytest.raises(PayloadLedgerError, match="frozen"):
                pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id=pin.owner_id, page=pin.members[:1])
            with pytest.raises(PayloadLedgerError, match="frozen"):
                require_source_pin_on(conn, target.binding, pin, owner_id=pin.owner_id)

        release_source_pin(ledger_db, admission=target, pin=pin)
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadLedgerError):
                pin_service.require_source_pin_page_on(conn, target.binding, pin, owner_id=pin.owner_id, page=page)
            assert matches_release_on(conn, pin)
            assert set(conn.scalars(select(pin_members.c.released_at))) == {conn.scalar(select(pins.c.released_at))}

    @pytest.mark.parametrize("defect", ["omitted", "extra", "tail", "released"])
    def test_pin_page_detects_unexpected_evidence_including_gaps_and_tail(
        self, ledger_db: LandscapeDB, tmp_path: Path, defect: str
    ) -> None:
        target, pin = _pinned(ledger_db, tmp_path)
        # Record a separate inconsistent pin without modifying any existing evidence.
        expected = pin.members
        if defect == "extra":
            expected = expected[:2] + expected[3:]
        elif defect == "tail":
            expected = expected[:-1]
        bad = replace(pin, pin_id="other", members=expected)
        page = bad.members[-1:] if defect == "tail" else bad.members[2:3]
        with ledger_db.write_connection() as conn:
            header = dict(conn.execute(select(pins)).mappings().one())
            header.update(pin_id=bad.pin_id, member_count=len(expected), manifest_hash=bad.manifest_hash)
            conn.execute(pins.insert().values(**header))
            rows = [dict(row) for row in conn.execute(select(pin_members).order_by(pin_members.c.sha256)).mappings()]
            if defect == "omitted":
                del rows[2]
            elif defect == "released":
                with pytest.raises(IntegrityError, match="payload_pin_members"), conn.begin_nested():
                    conn.execute(pin_members.insert().values(**dict(rows[2], pin_id=bad.pin_id, released_at=bad.expires_at)))
            conn.execute(pin_members.insert(), [dict(row, pin_id=bad.pin_id) for row in rows])
            if defect == "released":
                conn.execute(pins.update().where(pins.c.pin_id == bad.pin_id).values(released_at=bad.expires_at))
                conn.execute(
                    pin_members.update()
                    .where(pin_members.c.pin_id == bad.pin_id, pin_members.c.sha256 == page[0].sha256)
                    .values(released_at=bad.expires_at)
                )
        with ledger_db.write_connection() as conn:
            # The first page has its own current proof. Final confirmation
            # and release must still detect a discrepancy anywhere in the pin.
            if defect != "released":
                pin_service.require_source_pin_page_on(conn, target.binding, bad, owner_id=bad.owner_id, page=bad.members[:1])
            else:
                with pytest.raises(PayloadLedgerError):
                    pin_service.require_source_pin_page_on(conn, target.binding, bad, owner_id=bad.owner_id, page=bad.members[:1])
            with pytest.raises(PayloadLedgerError):
                pin_service.require_source_pin_page_on(conn, target.binding, bad, owner_id=bad.owner_id, page=page)
            with pytest.raises(PayloadLedgerError):
                require_source_pin_on(conn, target.binding, bad, owner_id=bad.owner_id)
            with pytest.raises(PayloadLedgerError):
                pin_service.release_pin_on(conn, target.binding, bad)
            assert not matches_release_on(conn, bad)
            assert matches_pin_on(conn, pin)

    def test_replay_inherits_source_only_claim(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        repo = make_factory(ledger_db).run_lifecycle
        source = RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id="origin")
        keys = {source.store.store_as(f"input-{i}".encode(), field_name="source_only", critical=i == 0) for i in range(5)}
        promoted = source.store.store_as(b"input-4", field_name="auxiliary", critical=True)
        repo.begin_run({}, "v1", run_id=source.run_id, payload_admission=source.admission, payload_associations=source.associations)
        token = leader_token_for(ledger_db, source.run_id)
        source.activate(token=token)
        repo.finalize_run(RunStatus.COMPLETED, coordination_token=token)

        target = RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id="copy")
        request = target.admission
        pin = prepare_source_pin(ledger_db, admission=request, source_run_id=source.run_id, mode=RunMode.REPLAY)
        assert pin is not None and {m.sha256 for m in pin.members} == keys
        inherited = target.inherit(pin)
        assert set(inherited.associations) == set(source.associations)
        assert prepare_source_pin(ledger_db, admission=inherited.admission, source_run_id=source.run_id, mode=RunMode.REPLAY) == pin
        repo.begin_run(
            {},
            "v1",
            run_id=target.run_id,
            run_mode=RunMode.REPLAY,
            replay_from_run_id=source.run_id,
            payload_admission=inherited.admission,
            payload_associations=inherited.associations,
        )
        with ledger_db.read_only_connection() as conn:
            assert matches_pin_on(conn, pin)
        inherited.activate(token=leader_token_for(ledger_db, target.run_id))
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(ledger_db, admission=inherited.admission, source_run_id=source.run_id, mode=RunMode.REPLAY)
        release_source_pin(ledger_db, admission=request, pin=pin)
        expected = {a.sha256 for a in source.associations if a.critical}
        assert promoted in expected and len(expected) == 2
        with ledger_db.read_only_connection() as conn:
            assert matches_release_on(conn, pin)
            evidence = conn.execute(
                select(obligations.c.sha256, obligations.c.critical).where(
                    obligations.c.holder_id == target.run_id, obligations.c.retirement_id.is_(None)
                )
            )
            assert set(evidence) == {(key, key in expected) for key in keys}

    @pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
    def test_live_obligations_include_source_only_and_deduplicate_repeat_publications(
        self, ledger_db: LandscapeDB, tmp_path: Path, mode: RunMode, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(inheritance, "_PAGE", 1)
        writer = _source(ledger_db, tmp_path)
        seal = writer.seal(_X, _Y)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), (PayloadAssociation("repeat", _X, True), PayloadAssociation("output", _Y, False)))
        writer.seal("f" * 64)
        _finish(writer, status=RunStatus.COMPLETED_WITH_FAILURES)
        other = _source(ledger_db, tmp_path, name="unrelated", empty=True)
        other_seal = other.seal("c" * 64)
        with other.transaction() as conn:
            other.publish(conn, (other_seal,), (PayloadAssociation("output", "c" * 64, True),), publication_id="other")
        _finish(other)
        target = _reserve(ledger_db, tmp_path)
        pin = prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=mode)
        assert pin is not None
        assert pin.holder == writer.authority.holder
        assert pin.owner_id == target.staging.reservation_id
        assert [m.sha256 for m in pin.members] == [_X, _Y]
        assert pin.members[1] == PinMember(_Y, seal.members[1].incarnation, seal.attempt_id)
        with ledger_db.read_only_connection() as conn:
            witnesses = conn.execute(pin_service.published_members(target.binding, writer.authority.holder)).all()
            assert len(witnesses) == 3
            assert {row.sha256 for row in witnesses} == {_X, _Y}
            assert all(row.byte_receipt == row.sha256 for row in witnesses)
            assert {(m.sha256, m.incarnation, m.attempt_id) for m in pin.members} <= {
                (row.sha256, row.incarnation, row.attempt_id) for row in witnesses
            }
        retry = replace(target, source_pin=pin)
        assert prepare_source_pin(ledger_db, admission=retry, source_run_id="origin", mode=mode) == pin
        with ledger_db.write_connection() as conn:
            require_source_pin_on(conn, target.binding, pin, owner_id=target.staging.reservation_id)
            _mark(conn)
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(ledger_db, admission=retry, source_run_id="origin", mode=mode)
        release_source_pin(ledger_db, admission=target, pin=pin)
        release_source_pin(ledger_db, admission=retry, pin=pin)
        with ledger_db.read_only_connection() as conn:
            assert matches_release_on(conn, pin)
            assert not matches_pin_on(conn, pin)

    def test_only_positive_empty_header_evidence_permits_a_zero_member_source(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _finish(_source(ledger_db, tmp_path, empty=True), status=RunStatus.EMPTY)
        _finish(_writer(ledger_db, tmp_path, run_id="missing-header"), status=RunStatus.EMPTY)
        target = _reserve(ledger_db, tmp_path)
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(ledger_db, admission=target, source_run_id="missing-header", mode=RunMode.REPLAY)
        assert prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.VERIFY) is None
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(pins.c.pin_id)) is None

    @pytest.mark.parametrize("missing", ["member", "association", "criticality"])
    def test_incomplete_duplicate_cannot_hide_behind_a_valid_publication(
        self, ledger_db: LandscapeDB, tmp_path: Path, missing: str
    ) -> None:
        _finish(_source(ledger_db, tmp_path))
        target = _reserve(ledger_db, tmp_path)
        # Keep the exact original. A second publisher has committed an
        # incomplete projection for the very same holder, digest and claim.
        with ledger_db.write_connection() as conn:
            header = dict(conn.execute(select(publications)).mappings().one())
            header.update(publication_id="other", operation_id="other", owner_table="rows", owner_key="row")
            conn.execute(publications.insert().values(**header))
            if missing != "member":
                member = dict(conn.execute(select(obligations)).mappings().one())
                member.update(publication_id="other", critical=True)
                conn.execute(obligations.insert().values(**member))
                if missing == "criticality":
                    field = dict(conn.execute(select(roles)).mappings().one())
                    field.update(publication_id="other", critical=False)
                    conn.execute(roles.insert().values(**field))
        with pytest.raises(PayloadLedgerError, match="publication"):
            prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.REPLAY)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(pins.c.pin_id)) is None

    @pytest.mark.parametrize("state", ["missing", "audit", "moving", "failed", "marked", "self", "live", "wrong-request", "committed"])
    def test_ineligible_source_or_target_cannot_open_a_pin(self, ledger_db: LandscapeDB, tmp_path: Path, state: str) -> None:
        target = _reserve(ledger_db, tmp_path)
        if state == "audit":
            make_factory(ledger_db).run_lifecycle.begin_run({}, "v1", run_id="origin")
            with ledger_db.write_connection() as conn:
                conn.execute(runs.update().values(status=RunStatus.COMPLETED, completed_at=read_landscape_decision_time(conn)))
        elif state != "missing":
            writer = _source(ledger_db, tmp_path)
            if state != "moving":
                _finish(writer, status=RunStatus.FAILED if state == "failed" else RunStatus.COMPLETED)
            if state == "marked":
                with ledger_db.write_connection() as conn:
                    _mark(conn)
        if state == "committed":
            make_factory(ledger_db).run_lifecycle.begin_run({}, "v1", run_id=target.staging.holder.holder_id, payload_admission=target)
        if state == "wrong-request":
            target = replace(target, request_id="foreign")
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(
                ledger_db,
                admission=target,
                source_run_id=target.staging.holder.holder_id if state == "self" else "origin",
                mode=RunMode.LIVE if state == "live" else RunMode.REPLAY,
            )
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(pins.c.pin_id)) is None

    def test_reservation_cannot_retarget_or_release_a_different_request(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _finish(_source(ledger_db, tmp_path))
        _finish(_source(ledger_db, tmp_path, name="second"))
        target = _reserve(ledger_db, tmp_path)
        pin = prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.REPLAY)
        assert pin is not None
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(ledger_db, admission=target, source_run_id="second", mode=RunMode.REPLAY)
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.VERIFY)
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(
                ledger_db, admission=replace(target, source_pin=replace(pin, pin_id="wrong")), source_run_id="origin", mode=RunMode.REPLAY
            )
        with pytest.raises(PayloadLedgerError):
            release_source_pin(ledger_db, admission=replace(target, request_id="other"), pin=pin)
        with pytest.raises(PayloadLedgerError):
            release_source_pin(ledger_db, admission=_reserve(ledger_db, tmp_path, run_id="other"), pin=pin)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(pins.c.pin_id)).scalars().all() == [pin.pin_id]
            assert matches_pin_on(conn, pin)
        release_source_pin(ledger_db, admission=target, pin=pin)
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.REPLAY)

    @pytest.mark.parametrize("released", [False, True])
    def test_only_a_released_target_rolls_back_the_pin_that_was_being_issued(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, released: bool
    ) -> None:
        _finish(_source(ledger_db, tmp_path))
        target = _reserve(ledger_db, tmp_path)
        observed: list[str] = []

        def after_issue(conn: Connection) -> datetime:
            now = read_landscape_decision_time(conn)
            issued = conn.scalar(select(pins.c.pin_id))
            if issued is None:
                return now
            observed.append(issued)
            return now + timedelta(hours=1)

        renew = inheritance.renew_staging_on

        def renew_after_issue(conn: Connection, binding: PayloadBinding, stage: PayloadAuthority) -> None:
            if released and conn.scalar(select(pins.c.pin_id)) is not None:
                authority.retire_staging_on(conn, binding, stage, retirement_id="purged")
            renew(conn, binding, stage)

        monkeypatch.setattr(authority, "read_landscape_decision_time", after_issue)
        monkeypatch.setattr(inheritance, "renew_staging_on", renew_after_issue)
        with pytest.raises(PayloadAuthorityError, match="a purge gave up the stored content") if released else nullcontext():
            prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.VERIFY)
        assert observed
        with ledger_db.read_only_connection() as conn:
            assert (conn.scalar(select(pins.c.pin_id)) is None) == released

    def test_release_can_settle_only_its_own_abandoned_generation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _finish(_source(ledger_db, tmp_path))
        target = _reserve(ledger_db, tmp_path)
        pin = prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.REPLAY)
        assert pin is not None
        with ledger_db.write_connection() as conn:
            authority.retire_staging_on(conn, target.binding, target.staging, retirement_id="abandoned")
        with pytest.raises(PayloadLedgerError):
            prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.REPLAY)
        release_source_pin(ledger_db, admission=target, pin=pin)
        with ledger_db.read_only_connection() as conn:
            assert matches_release_on(conn, pin)

    def test_lost_confirmation_requires_exact_retry(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _finish(_source(ledger_db, tmp_path))
        target = _reserve(ledger_db, tmp_path)
        with monkeypatch.context() as patch:
            patch.setattr(inheritance, "matches_pin_on", lambda conn, pin: False)
            with pytest.raises(PayloadCommitUnknown):
                prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.VERIFY)
        with ledger_db.read_only_connection() as conn:
            previous = conn.execute(select(pins.c.pin_id)).scalar_one()
        pin = prepare_source_pin(ledger_db, admission=target, source_run_id="origin", mode=RunMode.VERIFY)
        assert pin is not None and pin.pin_id == previous
        with monkeypatch.context() as patch:
            patch.setattr(inheritance, "matches_release_on", lambda conn, pin: False)
            with pytest.raises(PayloadCommitUnknown):
                release_source_pin(ledger_db, admission=target, pin=pin)
        release_source_pin(ledger_db, admission=target, pin=pin)
        with ledger_db.read_only_connection() as conn:
            assert matches_release_on(conn, pin)

    def test_ephemeral_source_requires_a_completed_unmarked_audit_only_header(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _finish(_source(ledger_db, tmp_path, name="durable", empty=True))
        factory = make_factory(ledger_db)
        factory.run_lifecycle.begin_run({}, "v1", run_id="origin", payload_admission=AuditOnlyAdmission())
        token = leader_token_for(ledger_db, "origin")
        for source in ("origin", "durable", "absent"):
            with pytest.raises(PayloadLedgerError):
                inheritance.check_ephemeral_source(ledger_db, source_run_id=source)
        factory.run_lifecycle.finalize_run(RunStatus.EMPTY, coordination_token=token)
        inheritance.check_ephemeral_source(ledger_db, source_run_id="origin")
        with ledger_db.write_connection() as conn:
            assert conn.scalar(select(pins.c.pin_id)) is None
            _mark(conn)
        with pytest.raises(PayloadLedgerError):
            inheritance.check_ephemeral_source(ledger_db, source_run_id="origin")


class TestSourceInheritance(InheritanceCases):
    """Exercise the SQLite writer and independent confirmation transaction."""
