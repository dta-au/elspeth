"""Commit the exact input list with the header, attribution and leader seat."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.payload_admission import AuditOnlyAdmission, PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadRunMode
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.schema import run_attributions_table as attributions
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import admit_run_on, load_admission_on, matches_admission_on
from elspeth.core.payload_ledger.permit import cancellation_for_permit
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import _BODY, _FIRST, _PERMIT, _RUN, _TWIN, promoted, staged
from tests.helpers.payload_headers import _header, _seat, admit_header_on
from tests.helpers.payload_writes import _another_process, owner_uses


class AdmissionCases:
    @pytest.mark.parametrize("web", [False, True])
    @pytest.mark.parametrize("empty", [False, True])
    def test_exact_inputs_and_attributed_supply(self, ledger_db: LandscapeDB, tmp_path: Path, web: bool, empty: bool) -> None:
        permit = _PERMIT if web else None
        context = staged(ledger_db, tmp_path, permit=permit)
        roles = () if empty else (replace(_FIRST, critical=False), _FIRST, _TWIN)
        for role in reversed(roles):
            assert context.store.store_as(_BODY, field_name=role.field_name, critical=role.critical) == role.sha256
        request = context.admission
        assert request.inputs == roles
        if roles:
            with pytest.raises(PayloadAdmissionError):
                replace(request, inputs=tuple(reversed(roles)))
            with pytest.raises(PayloadAdmissionError):
                replace(request, inputs=(*roles, _TWIN))
        assert not owner_uses(ledger_db, "RUN", _RUN)
        token = promoted(context, permit=permit)
        assert promoted(context, permit=permit) == token
        with _another_process(ledger_db) as other, other.read_only_connection() as conn:
            row = conn.execute(select(runs)).one()
            assert row.payload_mode == "RUNNABLE"
            assert row.payload_namespace == request.binding.namespace
            assert json.loads(row.payload_inputs_json) == [
                request.staging.worker_id,
                request.request_id,
                [[r.field_name, r.sha256, r.critical] for r in roles],
            ]
            assert load_admission_on(conn, request.binding, _RUN) == request
            assert matches_admission_on(conn, run_id=_RUN, admission=request, permit=permit)
            for changed in (
                replace(request, request_id="changed"),
                replace(request, inputs=(PayloadAssociation("extra", "a" * 64, False),)),
                replace(request, inputs=roles[1:] if roles else (_FIRST,)),
            ):
                assert not matches_admission_on(conn, run_id=_RUN, admission=changed, permit=permit)
            assert set(conn.execute(select(uses)).tuples()) == {
                (request.binding.namespace, "RUN", _RUN, purpose, "", r.sha256)
                for r in roles
                for purpose in (("CONTENT", "SUPPLIED") if web else ("CONTENT",))
            }
            assert conn.scalars(select(workers.c.worker_id)).all() == [token.worker_id]

    def test_dedicated_outer_transaction(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = staged(ledger_db, tmp_path).admission
        with (
            ledger_db.read_only_connection() as conn,
            pytest.raises(PayloadAdmissionError, match="write transaction"),
            admit_run_on(conn, run_id=_RUN, admission=request, permit=None),
        ):
            pytest.fail("reader admitted a run")
        with (
            ledger_db.write_connection() as conn,
            conn.begin_nested(),
            pytest.raises(PayloadAdmissionError, match="outer"),
            admit_run_on(conn, run_id=_RUN, admission=request, permit=None),
        ):
            pytest.fail("savepoint admitted a run")

    @pytest.mark.parametrize("fault", ["seat", "permit", "attribution", "worker", "commit", "abort"])
    def test_caught_failure_aborts_entire_header(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        context = staged(ledger_db, tmp_path, permit=_PERMIT)
        context.store.store(_BODY)
        request = context.admission
        coord = RunCoordinationRepository(ledger_db.engine)

        class Stop(Exception):
            pass

        with ledger_db.write_connection() as conn:
            with (
                pytest.raises(Stop if fault == "abort" else PayloadAdmissionError),
                admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as result,
            ):
                _header(conn, result, permit=replace(_PERMIT, permit_epoch=4) if fault == "permit" else _PERMIT)
                if fault != "seat":
                    _seat(conn, coord)
                if fault == "attribution":
                    conn.execute(attributions.delete())
                if fault == "worker":
                    conn.execute(workers.update().values(status="departed"))
                if fault == "commit":
                    conn.commit()
                if fault == "abort":
                    raise Stop
            assert not conn.in_transaction()
        with ledger_db.read_only_connection() as conn:
            for table in (runs, seats, permits, workers, attributions, uses):
                assert conn.execute(select(table)).first() is None
        promoted(context, permit=_PERMIT)

    def test_not_visible_until_outer_commit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        digest = context.store.store(_BODY)
        request = context.admission
        coord = RunCoordinationRepository(ledger_db.engine)
        with _another_process(ledger_db) as other:
            with ledger_db.write_connection() as conn:
                admit_header_on(conn, coord, request)
                with other.read_only_connection() as reader:
                    for table in (runs, seats, workers, uses):
                        assert reader.execute(select(table)).first() is None
            assert owner_uses(other, "RUN", _RUN) == {(request.binding.namespace, "RUN", _RUN, "CONTENT", "", digest)}

    @pytest.mark.parametrize("field", ["payload_admission_hash", "payload_inputs_json"])
    def test_immutable_header(self, ledger_db: LandscapeDB, tmp_path: Path, field: str) -> None:
        context = staged(ledger_db, tmp_path)
        promoted(context)
        with pytest.raises(IntegrityError), ledger_db.write_connection() as conn:
            conn.execute(runs.update().values({field: "b" * 64}))
        request = context.admission
        with ledger_db.read_only_connection() as conn:
            assert load_admission_on(conn, context.store.binding, _RUN) == request

    def test_cancel_requires_vacant_seat(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = cancellation_for_permit(ledger_db, root=tmp_path / "payload", permit=_PERMIT)
        coord = RunCoordinationRepository(ledger_db.engine)
        with (
            pytest.raises(PayloadAdmissionError, match="vacant"),
            ledger_db.write_connection() as conn,
            admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as result,
        ):
            _header(conn, result)
            _seat(conn, coord)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(runs)).first() is None

    def test_audit_only_is_explicit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = staged(ledger_db, tmp_path).admission
        coord = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=AuditOnlyAdmission(), permit=None) as result:
            _header(conn, result, permit=None)
            _seat(conn, coord)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(
                select(runs.c.payload_mode, runs.c.payload_namespace, runs.c.payload_inputs_json, runs.c.payload_admission_hash)
            ).one() == (PayloadRunMode.AUDIT_ONLY, None, None, None)
            assert matches_admission_on(conn, run_id=_RUN, admission=AuditOnlyAdmission(), permit=None)
            assert not matches_admission_on(conn, run_id=_RUN, admission=request, permit=None)
            assert conn.execute(select(uses)).first() is None


class TestSQLiteAdmission(AdmissionCases):
    """File-backed SQLite."""
