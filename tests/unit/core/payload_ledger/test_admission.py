"""A RUN is bound when its repository creates the header, permit and seat."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Connection, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import PoolProxiedConnection

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_admission import (
    AuditOnlyAdmission,
    ClaimRequest,
    PayloadAdmissionError,
    RunPayloadAdmission,
    SealedAttempt,
    VerifiedMember,
)
from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadBinding, PayloadHolderKind, PayloadLedgerError, PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    PayloadHolderState,
    payload_attempts_table,
    payload_holders_table,
    payload_pins_table,
    run_coordination_table,
    run_start_admissions_table,
    run_workers_table,
    runs_table,
)
from elspeth.core.payload_ledger import admission as admission_module
from elspeth.core.payload_ledger.admission import RunAdmissionResult, admit_run_on, resolve_run_authority_on
from elspeth.core.payload_ledger.attempts import claim_on, seal_on
from elspeth.core.payload_ledger.authority import _utc, permit_stage_identity, reserve_holder_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.provisioning import provision_payload_root

_RUN = "admission"
_PERMIT = RunStartPermitBinding(_RUN, "issued", 3, "a" * 64)


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _reserve(db: LandscapeDB, path: Path, *, run_id: str = _RUN, permit: RunStartPermitBinding | None = None) -> RunPayloadAdmission:
    binding = provision_payload_root(db, path / "payload")
    request, owner = ("request", "stager") if permit is None else permit_stage_identity(permit)
    with db.write_connection() as conn:
        stage = reserve_holder_on(
            conn,
            binding,
            kind=PayloadHolderKind.RUN,
            holder_id=run_id,
            owner_id=owner,
            request_id=request,
            permit=permit,
            expires_at=read_landscape_decision_time(conn) + timedelta(minutes=10),
        )
    return RunPayloadAdmission(binding, stage, request, (), PayloadRunMode.RUNNABLE)


def _assert_reservation_refused(conn: Connection, binding: PayloadBinding) -> None:
    with pytest.raises(PayloadAuthorityError, match="header"):
        reserve_holder_on(
            conn,
            binding,
            kind=PayloadHolderKind.RUN,
            holder_id=_RUN,
            owner_id="new-stager",
            request_id="new-request",
            expires_at=read_landscape_decision_time(conn) + timedelta(minutes=10),
        )


def _seal(db: LandscapeDB, admission: RunPayloadAdmission, *keys: str) -> SealedAttempt:
    with db.write_connection() as conn:
        pending = claim_on(
            conn, admission.binding, admission.staging, attempt_id=uuid4().hex, members=tuple(ClaimRequest(k * 64, True) for k in keys)
        )
    verified = tuple(VerifiedMember.for_attempt(pending, m, byte_receipt=m.sha256) for m in pending.members)
    with db.write_connection() as conn:
        return seal_on(conn, admission.binding, pending, verified=verified)


def _header(
    conn: Connection,
    result: RunAdmissionResult | None,
    *,
    permit: RunStartPermitBinding | None = _PERMIT,
    run_id: str = _RUN,
    replay_from_run_id: str | None = None,
) -> None:
    """Emulate just the caller's two INSERTs. The seat uses the real repository."""
    now = read_landscape_decision_time(conn)
    cancelled = result is not None and result.mode is PayloadRunMode.CANCELLED
    conn.execute(
        runs_table.insert().values(
            run_id=run_id,
            run_mode="replay" if replay_from_run_id is not None else "live",
            replay_from_run_id=replay_from_run_id,
            started_at=now,
            completed_at=now if cancelled else None,
            config_hash="a" * 64,
            settings_json="{}",
            rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
            canonical_version="v1",
            status=RunStatus.INTERRUPTED if cancelled else RunStatus.RUNNING,
            openrouter_catalog_sha256="b" * 64,
            openrouter_catalog_source="bundled",
            payload_generation=result.generation if result is not None else None,
            payload_mode=result.mode if result is not None else None,
            payload_admission_hash=result.admission_hash if result is not None else None,
        )
    )
    if permit is not None:
        conn.execute(
            run_start_admissions_table.insert().values(
                run_id=run_id,
                permit_id=permit.permit_id,
                permit_epoch=permit.permit_epoch,
                subject_hash=permit.subject_hash,
                state="prepared",
            )
        )


def _seat(conn: Connection, coordination: RunCoordinationRepository, *, run_id: str = _RUN) -> CoordinationToken:
    token = coordination.register_run_leader_on(
        conn, run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
    )
    coordination._finalize_leader_registration_on(conn, token=token, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS)
    return token


class AdmissionCases:
    def test_takeover_cannot_classify_an_unbound_or_missing_header_as_audit_only(self, ledger_db: LandscapeDB) -> None:
        from elspeth.core.payload_ledger.inspection import run_requires_payload_binding

        with ledger_db.write_connection() as conn:
            _header(conn, None, permit=None)
        with pytest.raises(PayloadBindingError):
            run_requires_payload_binding(ledger_db, _RUN)
        with pytest.raises(PayloadBindingError):
            run_requires_payload_binding(ledger_db, "absent")

    def test_unbound_run_is_neither_audit_only_nor_an_active_payload_generation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        coordinator = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn:
            _header(conn, None, permit=None)
            token = _seat(conn, coordinator)
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadAdmissionError), admit_run_on(conn, run_id=_RUN, admission=AuditOnlyAdmission(), permit=None):
                pytest.fail("unbound header was reinterpreted")
            assert not admission_module.matches_admission_on(conn, run_id=_RUN, admission=AuditOnlyAdmission(), permit=None)
            with pytest.raises(PayloadAdmissionError):
                resolve_run_authority_on(conn, binding, token=token)
            assert conn.execute(select(payload_holders_table)).all() == []
            assert conn.execute(select(runs_table.c.payload_mode)).scalar_one() is None
        with pytest.raises(DBAPIError), ledger_db.write_connection() as conn:
            conn.execute(runs_table.update().where(runs_table.c.run_id == _RUN).values(payload_mode=PayloadRunMode.AUDIT_ONLY))
        with ledger_db.write_connection() as conn:
            _assert_reservation_refused(conn, binding)

    def test_bound_header_cannot_be_reissued_by_update(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = _reserve(ledger_db, tmp_path)
        coordinator = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=request, permit=None) as result:
            _header(conn, result, permit=None)
            _seat(conn, coordinator)
        for values in (
            {"payload_mode": PayloadRunMode.CANCELLED},
            {"payload_admission_hash": "f" * 64},
            {"payload_mode": None, "payload_generation": None, "payload_admission_hash": None},
        ):
            with pytest.raises(DBAPIError), ledger_db.write_connection() as conn:
                conn.execute(runs_table.update().where(runs_table.c.run_id == _RUN).values(values))
        with ledger_db.read_only_connection() as conn:
            assert admission_module.matches_admission_on(conn, run_id=_RUN, admission=request, permit=None)

    def test_exact_admission_confirmation_is_read_only(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        request = _reserve(ledger_db, tmp_path, permit=_PERMIT)
        request = replace(request, sealed=(_seal(ledger_db, request, "e"),))
        coordinator = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.read_only_connection() as observer:
            assert not admission_module.matches_admission_on(observer, run_id=_RUN, admission=request, permit=_PERMIT)
        commit = ledger_db.engine.dialect.do_commit
        lost = False

        def lose_reply_once(raw: PoolProxiedConnection) -> None:
            nonlocal lost
            commit(raw)
            if not lost:
                lost = True
                raise DBAPIError(None, None, ConnectionResetError(), connection_invalidated=True)

        def confirm(connection: Connection) -> bool:
            return admission_module.matches_admission_on(connection, run_id=_RUN, admission=request, permit=_PERMIT)

        monkeypatch.setattr(ledger_db.engine.dialect, "do_commit", lose_reply_once)
        with (
            durable_transaction(ledger_db, confirm=confirm) as conn,
            admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as created,
        ):
            _header(conn, created)
            _seat(conn, coordinator)
        assert lost
        with ledger_db.read_only_connection() as observer:
            assert admission_module.matches_admission_on(observer, run_id=_RUN, admission=request, permit=_PERMIT)
            for other, permit in (
                (replace(request, request_id="other"), _PERMIT),
                (replace(request, sealed=()), _PERMIT),
                (replace(request, binding=replace(request.binding, store_id="other")), _PERMIT),
                (request, replace(_PERMIT, permit_id="other")),
                (request, None),
            ):
                assert not admission_module.matches_admission_on(observer, run_id=_RUN, admission=other, permit=permit)

    def test_requires_outer_writer_and_exact_staging_identity(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = _reserve(ledger_db, tmp_path)
        with ledger_db.engine.connect() as conn:
            with pytest.raises(PayloadAdmissionError), admit_run_on(conn, run_id=_RUN, admission=request, permit=None):
                pytest.fail("non-writer admitted")
            assert not conn.in_transaction()
        with ledger_db.write_connection() as conn:
            with (
                conn.begin_nested(),
                pytest.raises(PayloadAdmissionError),
                admit_run_on(conn, run_id=_RUN, admission=request, permit=None),
            ):
                pytest.fail("nested admission")
            for wrong in (
                replace(request, request_id="other"),
                replace(request, staging=replace(request.staging, reservation_id=uuid4().hex)),
                replace(request, staging=replace(request.staging, worker_id="other")),
                replace(request, staging=replace(request.staging, holder=replace(request.staging.holder, generation=2))),
                replace(request, binding=replace(request.binding, root_id="wrong")),
                AuditOnlyAdmission(),
            ):
                with pytest.raises(PayloadLedgerError), admit_run_on(conn, run_id=_RUN, admission=wrong, permit=None):
                    pytest.fail("reserved generation was bypassed")
            assert conn.execute(select(runs_table)).all() == []

    def test_manifest_must_match_all_and_only_verified_staging_work(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = _reserve(ledger_db, tmp_path)
        seal = _seal(ledger_db, request, "a", "b")
        altered = replace(seal.members[1], byte_receipt="changed")
        with ledger_db.write_connection() as conn:
            for manifest in ((), (replace(seal, members=seal.members[:1]),), (replace(seal, members=(seal.members[0], altered)),)):
                with (
                    pytest.raises(PayloadLedgerError),
                    admit_run_on(conn, run_id=_RUN, admission=replace(request, sealed=manifest), permit=None),
                ):
                    pytest.fail("unverified selection reached header creation")
            with pytest.raises(PayloadAdmissionError):
                replace(request, sealed=(seal, seal))
            claim_on(conn, request.binding, request.staging, attempt_id=uuid4().hex, members=(ClaimRequest("c" * 64, True),))
            with (
                pytest.raises(PayloadAdmissionError),
                admit_run_on(conn, run_id=_RUN, admission=replace(request, sealed=(seal,)), permit=None),
            ):
                pytest.fail("abandoned PENDING work became runnable")
            assert conn.execute(select(runs_table)).all() == []

    def test_borrowed_staging_requires_an_exact_source_pin(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = _reserve(ledger_db, tmp_path)
        original = _seal(ledger_db, request, "a")
        with ledger_db.write_connection() as conn:
            pending = claim_on(conn, request.binding, request.staging, attempt_id=uuid4().hex, members=(ClaimRequest("a" * 64, False),))
        borrowed = VerifiedMember.for_attempt(pending, pending.members[0], byte_receipt=original.members[0].byte_receipt)
        with ledger_db.write_connection() as conn:
            adopted = seal_on(conn, request.binding, pending, verified=(borrowed,))
        staged = replace(request, sealed=(original, adopted))
        with (
            ledger_db.write_connection() as conn,
            pytest.raises(PayloadAdmissionError),
            admit_run_on(conn, run_id=_RUN, admission=staged, permit=None),
        ):
            pytest.fail("unattributed borrowing reached admission")

    def test_source_pin_covers_exact_adoptions_through_header_commit(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.contracts.payload_identity import PayloadAssociation, PinMember
        from elspeth.core.payload_ledger.pins import issue_source_pin_on, release_pin_on
        from elspeth.core.payload_ledger.publication import publish_staging_on

        source = _reserve(ledger_db, tmp_path, run_id="origin")
        seal = _seal(ledger_db, source, "a", "b")
        source = replace(source, sealed=(seal,))
        coordinator = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id="origin", admission=source, permit=None) as created:
            _header(conn, created, permit=None, run_id="origin")
            _seat(conn, coordinator, run_id="origin")
            publish_staging_on(
                conn,
                source.binding,
                source.staging,
                admission=created,
                publication_id="origin-publication",
                operation_id="origin-inputs",
                owner_table="runs",
                owner_key="origin",
                seals=(seal,),
                associations=tuple(PayloadAssociation("input", m.sha256, True) for m in seal.members),
                source_load=None,
            )

        target = _reserve(ledger_db, tmp_path)
        members = tuple(PinMember(m.sha256, m.incarnation, seal.attempt_id) for m in seal.members)
        with ledger_db.write_connection() as conn:
            pin = issue_source_pin_on(
                conn,
                target.binding,
                source=source.staging.holder,
                members=members[:1],
                pin_id="target",
                owner_id=target.staging.reservation_id,
                duration=timedelta(minutes=3),
            )
            extra = issue_source_pin_on(
                conn,
                target.binding,
                source=source.staging.holder,
                members=members,
                pin_id="too-many",
                owner_id=target.staging.reservation_id,
                duration=timedelta(minutes=3),
            )
        with ledger_db.write_connection() as conn:
            pending = claim_on(
                conn, target.binding, target.staging, attempt_id=uuid4().hex, members=(ClaimRequest(members[0].sha256, False),)
            )
        verified = VerifiedMember.for_attempt(pending, pending.members[0], byte_receipt=seal.members[0].byte_receipt)
        with ledger_db.write_connection() as conn:
            copied = seal_on(conn, target.binding, pending, verified=(verified,))
        target = replace(target, sealed=(copied,), source_pin=pin)
        with (
            ledger_db.write_connection() as conn,
            pytest.raises(PayloadAdmissionError, match="Borrowed"),
            admit_run_on(conn, run_id=_RUN, admission=replace(target, source_pin=extra), permit=None),
        ):
            pytest.fail("extra source pin member accepted")
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id="other", admission=AuditOnlyAdmission(), permit=None) as empty:
            _header(conn, empty, permit=None, run_id="other")
            _seat(conn, coordinator, run_id="other")
        with (
            ledger_db.write_connection() as conn,
            pytest.raises(PayloadAdmissionError, match="Replay source"),
            admit_run_on(conn, run_id=_RUN, admission=target, permit=None) as result,
        ):
            _header(conn, result, permit=None, replay_from_run_id="other")
            _seat(conn, coordinator)
        with (
            monkeypatch.context() as patch,
            ledger_db.write_connection() as conn,
            pytest.raises(PayloadAdmissionError, match="pin expired"),
            admit_run_on(conn, run_id=_RUN, admission=target, permit=None) as result,
        ):
            _header(conn, result, permit=None, replay_from_run_id="origin")
            _seat(conn, coordinator)
            # The checks renew the pin once more before the decision. Its stored end is the one that counts.
            stored = select(payload_pins_table.c.expires_at).where(payload_pins_table.c.pin_id == pin.pin_id)
            assert _utc(conn.execute(stored).scalar_one()) > pin.expires_at
            patch.setattr(admission_module, "read_landscape_decision_time", lambda c: _utc(c.execute(stored).scalar_one()))
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=target, permit=None) as result:
            assert not result.existing
            _header(conn, result, permit=None, replay_from_run_id="origin")
            _seat(conn, coordinator)
        with ledger_db.write_connection() as conn:
            release_pin_on(conn, source.binding, pin)
            release_pin_on(conn, source.binding, extra)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=target, permit=None) as prior:
            assert prior == replace(result, existing=True)

    @pytest.mark.parametrize(
        "failure", ["missing-seat", "wrong-permit", "wrong-hash", "extra-attempt", "early-commit", "expired", "caller"]
    )
    def test_caught_failure_aborts_the_entire_header_transaction(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        request = _reserve(ledger_db, tmp_path, permit=_PERMIT)
        coordinator = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn:
            sampled: list[datetime] = []

            def expired(connection: Connection) -> datetime:
                assert connection is conn
                sampled.append(_utc(conn.execute(select(payload_holders_table.c.expires_at)).scalar_one()))
                return sampled[-1]

            with pytest.raises(PayloadAdmissionError), admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as result:
                inserted = replace(result, admission_hash="0" * 64) if failure == "wrong-hash" else result
                _header(conn, inserted, permit=replace(_PERMIT, permit_epoch=2) if failure == "wrong-permit" else _PERMIT)
                if failure != "missing-seat":
                    _seat(conn, coordinator)
                if failure == "extra-attempt":
                    claim_on(conn, request.binding, request.staging, attempt_id=uuid4().hex, members=(ClaimRequest("a" * 64, True),))
                if failure == "early-commit":
                    conn.commit()
                if failure == "expired":
                    monkeypatch.setattr(admission_module, "read_landscape_decision_time", expired)
                if failure == "caller":
                    raise PayloadAdmissionError("repository refused evidence")
            assert not conn.in_transaction()
            assert len(sampled) == (failure == "expired")
        with ledger_db.engine.connect() as observer:
            for table in (runs_table, run_start_admissions_table, run_coordination_table, run_workers_table, payload_attempts_table):
                assert observer.execute(select(table)).all() == []
            assert observer.execute(select(payload_holders_table.c.state)).scalar_one() == PayloadHolderState.STAGING

    def test_retry_and_prepared_restart_retain_promoted_generation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = _reserve(ledger_db, tmp_path, permit=_PERMIT)
        first, second = _seal(ledger_db, request, "a", "b"), _seal(ledger_db, request, "c")
        request = replace(request, sealed=(first, second))
        coordinator = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as created:
            assert not created.existing
            assert created.generation == request.staging.holder.generation
            assert created.mode is PayloadRunMode.RUNNABLE
            assert created.admission_hash is not None
            with pytest.raises(PayloadAdmissionError):
                created.require_staging_on(conn, request.binding, request.staging, (first,))
            _header(conn, created)
            original = _seat(conn, coordinator)
            created.require_staging_on(conn, request.binding, request.staging, (first,))
            with pytest.raises(PayloadAdmissionError):
                replace(created).require_staging_on(conn, request.binding, request.staging, (first,))
            with pytest.raises(PayloadAdmissionError):
                created.require_staging_on(conn, request.binding, request.staging, (replace(first, members=first.members[:1]),))
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadAdmissionError):
                created.require_staging_on(conn, request.binding, request.staging, (first,))
            for changed, permit in (
                (replace(request, sealed=(first,)), _PERMIT),
                (replace(request, request_id="other"), _PERMIT),
                (request, replace(_PERMIT, subject_hash="c" * 64)),
                (request, None),
            ):
                with pytest.raises(PayloadAdmissionError), admit_run_on(conn, run_id=_RUN, admission=changed, permit=permit):
                    pytest.fail("lost reply changed the admission")
            retry = replace(request, sealed=(second, first))
            with admit_run_on(conn, run_id=_RUN, admission=retry, permit=_PERMIT) as previous:
                assert previous == replace(created, existing=True)
                with pytest.raises(PayloadAdmissionError):
                    previous.require_staging_on(conn, request.binding, request.staging, (first,))
            assert conn.execute(select(payload_holders_table.c.state)).scalar_one() == PayloadHolderState.ACTIVE
            assert conn.execute(select(run_coordination_table.c.leader_epoch)).scalar_one() == 1
            assert conn.execute(select(runs_table.c.payload_admission_hash)).scalar_one() == created.admission_hash
        coordinator.release_seat(token=original)
        current = coordinator.acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, entry_point="prepared-restart"
        )
        with fenced_leader_transaction(
            ledger_db.engine, token=current, verb="prepared-ownership", window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
        ) as conn:
            for token, permit in ((original, _PERMIT), (current, None), (current, replace(_PERMIT, permit_epoch=4))):
                with pytest.raises(PayloadLedgerError):
                    resolve_run_authority_on(conn, request.binding, token=token, prepared_permit=permit)
            active = resolve_run_authority_on(conn, request.binding, token=current, prepared_permit=_PERMIT)
            assert active.holder == request.staging.holder and active.seat_epoch == 2
            claim_on(conn, request.binding, active, attempt_id=uuid4().hex, members=(ClaimRequest("f" * 64, True),))
        RunStartAdmissionRepository(ledger_db).mark_executing(_PERMIT, coordination_token=current)
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadAdmissionError):
                resolve_run_authority_on(conn, request.binding, token=current, prepared_permit=_PERMIT)
            assert resolve_run_authority_on(conn, request.binding, token=current) == active

    def test_header_is_not_visible_until_the_outer_commit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = _reserve(ledger_db, tmp_path)
        coordinator = RunCoordinationRepository(ledger_db.engine)
        with pytest.raises(LookupError, match="caller aborted"), ledger_db.write_connection() as conn:
            with admit_run_on(conn, run_id=_RUN, admission=request, permit=None) as result:
                _header(conn, result, permit=None)
                _seat(conn, coordinator)
                with ledger_db.engine.connect() as unrelated, unrelated.begin(), pytest.raises(PayloadAdmissionError):
                    result.require_staging_on(unrelated, request.binding, request.staging, ())
            assert conn.execute(select(payload_holders_table.c.state)).scalar_one() == PayloadHolderState.ACTIVE
            with ledger_db.engine.connect() as observer:
                assert observer.execute(select(runs_table)).all() == []
                assert observer.execute(select(payload_holders_table.c.state)).scalar_one() == PayloadHolderState.STAGING
            raise LookupError("caller aborted")
        with ledger_db.engine.connect() as observer:
            assert observer.execute(select(runs_table)).all() == []
            assert observer.execute(select(payload_holders_table.c.state)).scalar_one() == PayloadHolderState.STAGING

    @pytest.mark.parametrize("mismatch", ["occupied-seat", "later-epoch", "executing"])
    def test_cancellation_requires_vacant_initial_seat_and_prepared_permit(
        self, ledger_db: LandscapeDB, tmp_path: Path, mismatch: str
    ) -> None:
        request = replace(_reserve(ledger_db, tmp_path, permit=_PERMIT), mode=PayloadRunMode.CANCELLED, cancellation_id="cancel")
        with (
            ledger_db.write_connection() as conn,
            pytest.raises(PayloadAdmissionError),
            admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as result,
        ):
            _header(conn, result)
            if mismatch == "occupied-seat":
                _seat(conn, RunCoordinationRepository(ledger_db.engine))
            else:
                conn.execute(
                    run_coordination_table.insert().values(
                        run_id=_RUN, leader_epoch=2 if mismatch == "later-epoch" else 1, updated_at=read_landscape_decision_time(conn)
                    )
                )
            if mismatch == "executing":
                conn.execute(
                    run_start_admissions_table.update().where(run_start_admissions_table.c.run_id == _RUN).values(state="executing")
                )
        with ledger_db.read_only_connection() as observer:
            assert observer.scalars(select(runs_table.c.run_id)).all() == []
            assert observer.scalars(select(payload_holders_table.c.state)).all() == [PayloadHolderState.STAGING]

    def test_pre_promotion_cancellation_settles_all_staged_work(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.core.payload_ledger.inspection import run_requires_payload_binding

        request = _reserve(ledger_db, tmp_path, permit=_PERMIT)
        sealed = _seal(ledger_db, request, "a")
        with ledger_db.write_connection() as conn:
            pending = claim_on(conn, request.binding, request.staging, attempt_id=uuid4().hex, members=(ClaimRequest("b" * 64, True),))
        cancelled = replace(request, mode=PayloadRunMode.CANCELLED, cancellation_id="cancel")
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=cancelled, permit=_PERMIT) as result:
            _header(conn, result)
            conn.execute(run_coordination_table.insert().values(run_id=_RUN, leader_epoch=1, updated_at=read_landscape_decision_time(conn)))
        assert not run_requires_payload_binding(ledger_db, _RUN)
        with ledger_db.write_connection() as conn:
            assert admission_module.matches_admission_on(conn, run_id=_RUN, admission=cancelled, permit=_PERMIT)
            _assert_reservation_refused(conn, request.binding)
            assert conn.execute(select(runs_table.c.status)).scalar_one() == RunStatus.INTERRUPTED
            assert conn.execute(select(payload_holders_table.c.state)).scalar_one() == PayloadHolderState.RETIRED
            assert {r.attempt_id: (r.state, r.disposition_id) for r in conn.execute(select(payload_attempts_table))} == {
                pending.attempt_id: (PayloadAttemptState.INVALIDATED, "cancel"),
                sealed.attempt_id: (PayloadAttemptState.RETIRED, "cancel"),
            }
            with admit_run_on(conn, run_id=_RUN, admission=cancelled, permit=_PERMIT) as result:
                assert result.existing
            for wrong in (replace(cancelled, cancellation_id="different"), request):
                with pytest.raises(PayloadAdmissionError), admit_run_on(conn, run_id=_RUN, admission=wrong, permit=_PERMIT):
                    pytest.fail("cancellation rebound")

    def test_audit_only_is_explicit_and_cannot_supply_payload_authority(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.core.payload_ledger.inspection import run_requires_payload_binding

        coordinator = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=AuditOnlyAdmission(), permit=None) as result:
            assert (result.mode, result.generation, result.admission_hash) == (PayloadRunMode.AUDIT_ONLY, None, None)
            _header(conn, result, permit=None)
            token = _seat(conn, coordinator)
        assert not run_requires_payload_binding(ledger_db, _RUN)
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            assert admission_module.matches_admission_on(conn, run_id=_RUN, admission=AuditOnlyAdmission(), permit=None)
            _assert_reservation_refused(conn, binding)
            assert conn.execute(select(payload_holders_table)).all() == []
            with pytest.raises(PayloadAdmissionError):
                resolve_run_authority_on(conn, binding, token=token)
            with pytest.raises(PayloadAdmissionError), admit_run_on(conn, run_id=_RUN, admission=AuditOnlyAdmission(), permit=_PERMIT):
                pytest.fail("a permit was attached to the audit-only header")


class TestSQLiteAdmission(AdmissionCases):
    """Run the shared cases against SQLite."""
