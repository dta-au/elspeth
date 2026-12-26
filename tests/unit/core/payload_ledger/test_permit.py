"""Recover the exact issued Web permit without granting a leader token."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Row, select

from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import ClaimRequest, PayloadAdmissionError, RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAuthorityError, PayloadLedgerError, PayloadRunMode
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadHolderState
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import authority
from elspeth.core.payload_ledger import permit as web
from elspeth.core.payload_ledger.admission import admit_run_on
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadRequest
from tests.fixtures.landscape import expire_leader_seat, leader_token_for, make_factory
from tests.unit.core.payload_ledger.test_admission import _header, _seat

_PERMIT = RunStartPermitBinding("web-run", "web-permit", 2, "a" * 64)
_BODY = b"staged blob"
_FIRST = PayloadAssociation("web_blob:first", sha256(_BODY).hexdigest(), True)
_TWIN = replace(_FIRST, field_name="web_blob:second")
_OTHER = PayloadAssociation("web_blob:third", sha256(b"third").hexdigest(), True)


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'permit.db'}") as db:
        yield db


def _stage(db: LandscapeDB, path: Path, *roles: PayloadAssociation) -> RunPayloadContext:
    return web.stage_for_permit(db, root=path / "payload", permit=_PERMIT, expected_blobs=roles)


def _begin(context: RunPayloadContext) -> None:
    make_factory(context.db).run_lifecycle.begin_run(
        {},
        "v1",
        run_id=_PERMIT.run_id,
        run_start_permit=_PERMIT,
        payload_admission=context.admission,
        payload_associations=context.associations,
        openrouter_catalog_sha256="e" * 64,
        openrouter_catalog_source="bundled",
    )


def _cancel(db: LandscapeDB, path: Path) -> RunPayloadAdmission:
    admission = web.cancellation_for_permit(db, root=path / "payload", permit=_PERMIT)
    result = make_factory(db).run_lifecycle.materialize_cancelled_permit(
        _PERMIT, {}, "v1", payload_admission=admission, openrouter_catalog_sha256="e" * 64, openrouter_catalog_source="bundled"
    )
    assert result.status is RunStatus.INTERRUPTED
    return admission


def _pending(db: LandscapeDB, context: RunPayloadContext) -> str:
    stage = context.admission
    with db.write_connection() as conn:
        claim = claim_on(conn, stage.binding, stage.staging, attempt_id=uuid4().hex, members=(ClaimRequest("f" * 64, True),))
    return claim.attempt_id


def _but_for_the_end(row: Row[Any]) -> dict[str, object]:
    return {name: value for name, value in row._mapping.items() if name != "expires_at"}


class PermitCases:
    def test_a_promoted_holder_without_its_header_publication_cannot_be_rehydrated(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        admission = _stage(ledger_db, tmp_path).admission
        coordination = make_factory(ledger_db).run_coordination
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_PERMIT.run_id, admission=admission, permit=_PERMIT) as result:
            _header(conn, result, run_id=_PERMIT.run_id, permit=_PERMIT)
            _seat(conn, coordination, run_id=_PERMIT.run_id)
        for recover in (web.stage_for_permit, web.cancellation_for_permit):
            with pytest.raises(PayloadAdmissionError, match="publication"):
                recover(ledger_db, root=tmp_path / "payload", permit=_PERMIT)

    def test_no_second_run_or_marked_recovery_from_a_prepared_permit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = _stage(ledger_db, tmp_path)
        _begin(stage)
        with ledger_db.write_connection() as conn:
            conn.execute(runs.update().where(runs.c.run_id == _PERMIT.run_id).values(payloads_purged_at=read_landscape_decision_time(conn)))
        for permit in (_PERMIT, replace(_PERMIT, run_id="other")):
            for recover in (web.stage_for_permit, web.cancellation_for_permit):
                with pytest.raises(PayloadAdmissionError):
                    recover(ledger_db, root=tmp_path / "payload", permit=permit)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(holders.c.holder_id)).scalar_one() == _PERMIT.run_id

    def test_web_policy_drives_first_deadline_and_recovered_operations_but_cannot_extend_it(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        root = tmp_path / "payload"
        first = RunPayloadPolicy(staging_duration=timedelta(minutes=2), max_members=2)
        context = web.stage_for_permit(ledger_db, root=root, permit=_PERMIT, policy=first)
        assert context.store._policy is first
        with ledger_db.read_only_connection() as conn:
            row = conn.execute(select(holders)).one()
            # The stage itself is progress and may have renewed the end already. The first end stays on record.
            assert row.created_at < row.reserved_until <= row.created_at + first.staging_duration
            assert row.reserved_until <= row.expires_at < row.created_at + 2 * first.staging_duration
        second = replace(first, staging_duration=timedelta(minutes=20), max_members=1)
        restored = web.stage_for_permit(ledger_db, root=root, permit=_PERMIT, policy=second)
        assert restored.store._policy is second and restored.admission == context.admission
        with ledger_db.read_only_connection() as conn:
            renewed = conn.execute(select(holders)).one()
        # Recovery is progress. It starts the period of the first policy again, never the longer one of the second.
        assert _but_for_the_end(renewed) == _but_for_the_end(row)
        assert row.expires_at <= renewed.expires_at < row.created_at + second.staging_duration
        _begin(restored)
        prepared = web.stage_for_permit(ledger_db, root=root, permit=_PERMIT, policy=second)
        assert prepared.store._policy is second
        assert web.cancellation_for_permit(ledger_db, root=root, permit=_PERMIT, policy=second) == prepared.admission

    def test_lost_staging_reply_recovers_once_also_after_the_end_of_the_reservation(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(RunPayloadRequest, "matches_on", lambda *args: False)
            with pytest.raises(PayloadCommitUnknown):
                _stage(ledger_db, tmp_path, _FIRST)
        with ledger_db.read_only_connection() as conn:
            original = conn.execute(select(holders)).one()
        context = _stage(ledger_db, tmp_path, _FIRST)
        assert context.admission.staging.reservation_id == original.reservation_id
        context.store.store_as(_BODY, field_name=_FIRST.field_name, critical=True)
        with monkeypatch.context() as patch:
            with ledger_db.read_only_connection() as conn:
                end = authority._utc(conn.execute(select(holders.c.expires_at)).scalar_one())
            assert end >= authority._utc(original.reserved_until)
            patch.setattr(authority, "read_landscape_decision_time", lambda conn: end)
            # A Web reservation ends with its permit. The time alone does not end it.
            assert _stage(ledger_db, tmp_path, _FIRST).admission.staging == context.admission.staging
            assert _cancel(ledger_db, tmp_path).staging == context.admission.staging

    def test_unpromoted_permit_cannot_be_abandoned_as_a_direct_run(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = _stage(ledger_db, tmp_path)
        admission = context.admission
        with ledger_db.read_only_connection() as conn:
            row = conn.execute(select(holders)).one()
        assert row.expire_unadmitted is False
        direct = RunPayloadRequest(row.holder_id, row.owner_id, row.request_id, authority._utc(row.expires_at))
        with pytest.raises(PayloadAuthorityError):
            RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id=context.run_id, request=direct)
        with pytest.raises(PayloadAdmissionError):
            RunPayloadContext.from_admission(ledger_db, admission=admission, associations=())
        with pytest.raises(PayloadAuthorityError), ledger_db.write_connection() as conn:
            authority.retire_staging_on(
                conn, context.store.binding, admission.staging, retirement_id="without-header", cancellation_permit=_PERMIT
            )
        with pytest.raises(PayloadLedgerError):
            context.retire_staging()
        with (
            pytest.raises(PayloadLedgerError),
            ledger_db.write_connection() as conn,
            admit_run_on(conn, run_id=context.run_id, admission=admission, permit=None),
        ):
            pytest.fail("A direct writer entered a Web permit admission")
        assert _cancel(ledger_db, tmp_path).mode is PayloadRunMode.CANCELLED

    def test_direct_reservation_cannot_be_recovered_as_a_permit_with_the_same_ids(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request, owner = authority.permit_stage_identity(_PERMIT)
        direct = replace(RunPayloadRequest.create(ledger_db, run_id=_PERMIT.run_id), request_id=request, owner_id=owner)
        context = RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id=direct.run_id, request=direct)
        admission = context.admission
        with pytest.raises(PayloadAdmissionError):
            _stage(ledger_db, tmp_path)
        with pytest.raises(PayloadAdmissionError):
            _cancel(ledger_db, tmp_path)
        with (
            pytest.raises(PayloadAdmissionError),
            ledger_db.write_connection() as conn,
            admit_run_on(conn, run_id=context.run_id, admission=admission, permit=_PERMIT),
        ):
            pytest.fail("A direct reservation was consumed by a Web permit")
        context.retire_staging()

    def test_staging_recovery_refuses_missing_roles_and_rechecks_actual_sealed_bytes(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = _stage(ledger_db, tmp_path, _FIRST)
        key = stage.store.store_as(_BODY, field_name=_FIRST.field_name, critical=True)
        for roles in ((), (_OTHER,), (_FIRST, _FIRST), (replace(_FIRST, critical=False),), (replace(_FIRST, field_name="unrelated"),)):
            with pytest.raises(PayloadAdmissionError):
                _stage(ledger_db, tmp_path, *roles)
        with pytest.raises(PayloadLedgerError):
            web.stage_for_permit(ledger_db, root=tmp_path / "different", permit=_PERMIT, expected_blobs=(_FIRST,))
        assert not (tmp_path / "different").exists()
        (stage.store.binding.root / key[:2] / key).write_bytes(b"changed")
        with pytest.raises(IntegrityError):
            _stage(ledger_db, tmp_path, _FIRST)

    def test_stage_retry_preserves_first_deadline_seals_and_exact_blob_roles(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        original = _stage(ledger_db, tmp_path, _FIRST, _TWIN, _OTHER)
        assert original.associations == ()
        assert original.store.store_as(_BODY, field_name=_FIRST.field_name, critical=True) == _FIRST.sha256
        with ledger_db.read_only_connection() as conn:
            before = conn.execute(select(holders)).one()
        recovered = _stage(ledger_db, tmp_path, _OTHER, _TWIN, _FIRST)
        assert recovered.admission == original.admission
        assert recovered.associations == (_FIRST, _TWIN)
        assert recovered.store.retrieve(_FIRST.sha256) == _BODY
        assert recovered.store.store_as(_BODY, field_name=_TWIN.field_name, critical=True) == _FIRST.sha256
        recovered.store.store_as(b"third", field_name=_OTHER.field_name, critical=True)
        assert len(recovered.admission.sealed) == 2
        with ledger_db.read_only_connection() as conn:
            after = conn.execute(select(holders)).one()
            assert _but_for_the_end(after) == _but_for_the_end(before) and after.expires_at >= before.expires_at
            assert len(conn.execute(select(attempts)).all()) == 2
            assert conn.scalar(select(runs.c.run_id)) is None

    @pytest.mark.parametrize("phase", ["staging", "prepared", "cancelled"])
    def test_permit_identity_refuses_a_different_id_epoch_or_subject(self, ledger_db: LandscapeDB, tmp_path: Path, phase: str) -> None:
        context = _stage(ledger_db, tmp_path)
        if phase == "prepared":
            _begin(context)
        elif phase == "cancelled":
            _cancel(ledger_db, tmp_path)
        with ledger_db.read_only_connection() as conn:
            before = conn.execute(select(holders)).one()
        for wrong in (replace(_PERMIT, permit_id="other"), replace(_PERMIT, permit_epoch=3), replace(_PERMIT, subject_hash="b" * 64)):
            for recover in (web.stage_for_permit, web.cancellation_for_permit):
                with pytest.raises(PayloadAdmissionError):
                    recover(ledger_db, root=tmp_path / "payload", permit=wrong)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(holders)).one() == before

    def test_live_pending_refuses_resume_without_ending_protection_until_cancellation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = _stage(ledger_db, tmp_path, _FIRST)
        context.store.store_as(_BODY, field_name=_FIRST.field_name, critical=True)
        pending = _pending(ledger_db, context)
        with pytest.raises(PayloadAdmissionError, match="pending"):
            _stage(ledger_db, tmp_path, _FIRST)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(attempts.c.state).where(attempts.c.attempt_id == pending)) == PayloadAttemptState.PENDING
        decision = _cancel(ledger_db, tmp_path)
        assert decision.mode is PayloadRunMode.CANCELLED and not decision.sealed
        assert _cancel(ledger_db, tmp_path) == decision
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.RETIRED
            assert set(conn.scalars(select(attempts.c.state))) == {PayloadAttemptState.RETIRED, PayloadAttemptState.INVALIDATED}
            assert conn.scalar(select(publications.c.publication_id)) is None
        with pytest.raises(PayloadAdmissionError):
            _stage(ledger_db, tmp_path, _FIRST)

    def test_cancellation_without_previous_staging_repeats_the_same_disposition(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        first = _cancel(ledger_db, tmp_path)
        assert first.mode is PayloadRunMode.CANCELLED and first.cancellation_id is not None
        assert first == _cancel(ledger_db, tmp_path)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(holders.c.generation, holders.c.retirement_id)).one() == (1, first.cancellation_id)
            assert conn.execute(select(runs.c.payload_mode, runs.c.payload_admission_hash)).one() == (
                PayloadRunMode.CANCELLED,
                first.fingerprint(_PERMIT),
            )

    def test_prepared_reuses_exact_header_and_only_activates_under_new_seat(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = _stage(ledger_db, tmp_path, _FIRST, _TWIN)
        for role in (_FIRST, _TWIN):
            stage.store.store_as(_BODY, field_name=role.field_name, critical=True)
        stage.store.store_as(b"third", field_name="preflight", critical=False)
        _begin(stage)
        token = leader_token_for(ledger_db, _PERMIT.run_id)
        stage.activate(token=token, prepared_permit=_PERMIT)
        identifier = stage.admission.staging.reservation_id
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(publications.c.publication_id, publications.c.operation_id)).one() == (
                stable_hash(("run-header", identifier)),
                f"run-header:{identifier}",
            )
        recovered = _stage(ledger_db, tmp_path, _TWIN, _FIRST)
        assert recovered.admission == stage.admission and recovered.associations == stage.associations
        assert recovered.store.authority.token is None
        with pytest.raises(PayloadLedgerError):
            recovered.store.retrieve(_FIRST.sha256)
        _begin(recovered)
        assert leader_token_for(ledger_db, _PERMIT.run_id) == token
        for wrong in ((_FIRST,), (_FIRST, _TWIN, _OTHER), (replace(_FIRST, sha256=_OTHER.sha256), _TWIN)):
            with pytest.raises(PayloadAdmissionError):
                _stage(ledger_db, tmp_path, *wrong)
        expire_leader_seat(ledger_db, _PERMIT.run_id)
        next_token = make_factory(ledger_db).run_coordination.acquire_run_leadership(
            run_id=_PERMIT.run_id,
            worker_id=mint_worker_id(_PERMIT.run_id),
            entry_point="prepared-restart",
            window_seconds=80,
            payload_binding=recovered.admission.binding,
        )
        assert next_token.leader_epoch == token.leader_epoch + 1
        assert recovered.activate(token=next_token, prepared_permit=_PERMIT).retrieve(_FIRST.sha256) == _BODY
        RunStartAdmissionRepository(ledger_db).mark_executing(_PERMIT, coordination_token=next_token)
        for recover in (web.stage_for_permit, web.cancellation_for_permit):
            with pytest.raises(PayloadAdmissionError):
                recover(ledger_db, root=tmp_path / "payload", permit=_PERMIT)

    def test_prepared_cancellation_recovers_original_runnable_header_and_repeats_it(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = _stage(ledger_db, tmp_path, _FIRST)
        stage.store.store_as(_BODY, field_name=_FIRST.field_name, critical=True)
        _begin(stage)
        expire_leader_seat(ledger_db, _PERMIT.run_id)
        assert _cancel(ledger_db, tmp_path) == stage.admission
        assert _cancel(ledger_db, tmp_path) == stage.admission
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(runs.c.status, runs.c.payload_mode)).one() == (RunStatus.INTERRUPTED, PayloadRunMode.RUNNABLE)
        with pytest.raises(PayloadAdmissionError):
            _stage(ledger_db, tmp_path, _FIRST)


class TestSQLitePermit(PermitCases):
    """Synthetic Web admission on a real, file-backed Landscape."""
