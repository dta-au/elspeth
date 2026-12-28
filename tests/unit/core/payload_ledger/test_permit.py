"""Recovery uses verified originals before commit and the exact header after it."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.permit import cancellation_for_permit, stage_for_permit
from tests.fixtures.landscape import expire_leader_seat
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import (
    _BODY,
    _FIRST,
    _OTHER,
    _PERMIT,
    _RUN,
    _TWIN,
    WEB_POLICY,
    cancel_permit,
    promoted,
    stage_blobs,
    staged,
)
from tests.helpers.payload_writes import owner_uses


class PermitCases:
    def test_rebuild_every_uncommitted_blob(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payload"
        partial = staged(ledger_db, tmp_path, permit=_PERMIT, expected_blobs=(_FIRST, _OTHER))
        partial.store.store_as(_BODY, field_name=_FIRST.field_name, critical=True)
        retry = staged(ledger_db, tmp_path, permit=_PERMIT, expected_blobs=(_FIRST, _OTHER))
        assert retry.admission.inputs == ()
        assert not owner_uses(ledger_db, "RUN", _RUN)
        complete = stage_blobs(ledger_db, root, _PERMIT, (("first", _BODY), ("third", b"third")))
        assert complete.admission.inputs == (_FIRST, _OTHER)
        token = promoted(complete, permit=_PERMIT)
        store = complete.activate(token=token, prepared_permit=_PERMIT)
        assert store.retrieve(_FIRST.sha256) == _BODY
        assert store.retrieve(_OTHER.sha256) == b"third"

    def test_prepared_keeps_all_roles_and_checks_bytes(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payload"
        initial = stage_blobs(ledger_db, root, _PERMIT, (("first", _BODY), ("second", _BODY)))
        initial.store.store_as(b"third", field_name="preflight", critical=False)
        token = promoted(initial, permit=_PERMIT)
        recovered = staged(ledger_db, tmp_path, permit=_PERMIT, expected_blobs=(_TWIN, _FIRST))
        assert recovered.admission == initial.admission
        assert recovered.admission.inputs == (replace(_OTHER, field_name="preflight", critical=False), _FIRST, _TWIN)
        assert recovered.store.authority.token is None
        with pytest.raises(PayloadAdmissionError):
            recovered.store.retrieve(_FIRST.sha256)
        assert promoted(recovered, permit=_PERMIT) == token
        for roles in (
            (_FIRST,),
            (_FIRST, _TWIN, _OTHER),
            (replace(_FIRST, sha256=_OTHER.sha256), _TWIN),
            (_FIRST, _FIRST),
            (replace(_FIRST, critical=False), _TWIN),
        ):
            with pytest.raises(PayloadAdmissionError):
                staged(ledger_db, tmp_path, permit=_PERMIT, expected_blobs=roles)
        with pytest.raises(PayloadAdmissionError):
            recovered.activate(token=token)
        for policy in (replace(WEB_POLICY, read_user_id="other"), replace(WEB_POLICY, read_auth_provider_type="azure")):
            with pytest.raises(PayloadAdmissionError):
                staged(ledger_db, tmp_path, permit=_PERMIT, policy=policy, expected_blobs=(_FIRST, _TWIN)).activate(
                    token=token, prepared_permit=_PERMIT
                )
        assert recovered.activate(token=token, prepared_permit=_PERMIT).retrieve(_FIRST.sha256) == _BODY
        path = root / _FIRST.sha256[:2] / _FIRST.sha256
        path.write_bytes(b"wrong")
        with pytest.raises(IntegrityError):
            recovered.activate(token=token, prepared_permit=_PERMIT)
        path.write_bytes(_BODY)
        RunStartAdmissionRepository(ledger_db).mark_executing(_PERMIT, coordination_token=token)
        for recover in (stage_for_permit, cancellation_for_permit):
            with pytest.raises(PayloadAdmissionError, match="PREPARED"):
                recover(ledger_db, root=root, permit=_PERMIT, policy=WEB_POLICY)

    @pytest.mark.parametrize("cancelled", [True, False])
    def test_permit_identity(self, ledger_db: LandscapeDB, tmp_path: Path, cancelled: bool) -> None:
        root = tmp_path / "payload"
        if cancelled:
            cancel_permit(ledger_db, root, _PERMIT)
        else:
            promoted(staged(ledger_db, tmp_path, permit=_PERMIT), permit=_PERMIT)
        for wrong in (
            replace(_PERMIT, permit_id="other"),
            replace(_PERMIT, permit_epoch=4),
            replace(_PERMIT, subject_hash="b" * 64),
            replace(_PERMIT, run_id="other"),
        ):
            for recover in (stage_for_permit, cancellation_for_permit):
                with pytest.raises(PayloadAdmissionError):
                    recover(ledger_db, root=root, permit=wrong, policy=WEB_POLICY)

    @pytest.mark.parametrize("partial", [True, False])
    def test_cancellation_is_vacant_and_repeatable(self, ledger_db: LandscapeDB, tmp_path: Path, partial: bool) -> None:
        root = tmp_path / "payload"
        if partial:
            stage_blobs(ledger_db, root, _PERMIT, (("first", _BODY),))
        first = cancel_permit(ledger_db, root, _PERMIT)
        assert first.mode is PayloadRunMode.CANCELLED and first.inputs == ()
        assert cancel_permit(ledger_db, root, _PERMIT) == first
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(seats.c.leader_worker_id, seats.c.leader_epoch, seats.c.leader_heartbeat_expires_at)).one() == (
                None,
                1,
                None,
            )
            assert conn.execute(select(runs.c.status, runs.c.payload_mode, runs.c.payload_admission_hash)).one() == (
                RunStatus.INTERRUPTED,
                "CANCELLED",
                first.fingerprint(),
            )
            assert conn.scalar(select(runs.c.completed_at)) is not None
            assert conn.scalar(select(permits.c.state)) == "prepared"
            assert not conn.execute(select(workers)).all()
            assert not conn.execute(select(uses)).all()
        with pytest.raises(PayloadAdmissionError):
            staged(ledger_db, tmp_path, permit=_PERMIT)

    def test_prepared_cancellation_retains_inputs(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payload"
        initial = stage_blobs(ledger_db, root, _PERMIT, (("first", _BODY),))
        promoted(initial, permit=_PERMIT)
        expire_leader_seat(ledger_db, _RUN)
        for _ in range(2):
            assert cancel_permit(ledger_db, root, _PERMIT) == initial.admission
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(runs.c.status, runs.c.payload_mode)).one() == (RunStatus.INTERRUPTED, PayloadRunMode.RUNNABLE)
        assert owner_uses(ledger_db, "RUN", _RUN) == {
            (initial.store.binding.namespace, "RUN", _RUN, p, "", _FIRST.sha256) for p in ("CONTENT", "SUPPLIED")
        }
        with pytest.raises(PayloadAdmissionError):
            staged(ledger_db, tmp_path, permit=_PERMIT, expected_blobs=(_FIRST,))


class TestSQLitePermit(PermitCases):
    """File-backed SQLite."""
