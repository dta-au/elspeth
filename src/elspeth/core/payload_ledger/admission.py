"""Bind a RUN at header creation on the run repository's write connection.

The repository still inserts the header, permit and leadership seat. Use a
dedicated write transaction: leader deadline issuance cannot use a savepoint.
The outer owner alone commits. A failed header composition aborts that whole
transaction even if the repository catches the exception.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import Connection, event, select
from sqlalchemy.engine import RootTransaction

from elspeth.contracts.advisory_locks import ELSPETH_PAYLOAD_RUN_LOCK_CLASSID
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_admission import AuditOnlyAdmission, PayloadAdmissionError, RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAuthority, PayloadBinding, PayloadRunMode, _validate_id
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.lease_deadlines import rollback_failed_commit
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.landscape.schema import run_attributions_table as attributions
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.inheritance import _source_on, inherit_on
from elspeth.core.payload_ledger.provisioning import PARENT_NAMESPACE, require_ready_registration_on
from elspeth.core.payload_ledger.uses import membership_uses, recorded_on, write_uses_on


def permit_stage_identity(permit: RunStartPermitBinding) -> tuple[str, str]:
    """Return the request and owner committed for this exact Web permit."""
    request = stable_hash(("web-stage", permit.run_id, permit.permit_id, str(permit.permit_epoch), permit.subject_hash))
    return request, stable_hash(("web-owner", request))


def lock_run_admission_on(conn: Connection, run_id: str) -> None:
    """Serialize initial staging and audit-only admission before a RUN row exists."""
    _writer(conn)
    _validate_id(run_id, 64)
    if conn.dialect.name == "sqlite":
        # BEGIN IMMEDIATE already excludes a competing first writer.
        return
    if conn.dialect.name != "postgresql":
        raise PayloadAdmissionError("Unsupported database for RUN admission")
    conn.exec_driver_sql(
        "SELECT pg_catalog.pg_advisory_xact_lock(%s, pg_catalog.hashtext(%s))",
        (ELSPETH_PAYLOAD_RUN_LOCK_CLASSID, run_id),
    )


@dataclass(frozen=True, slots=True)
class RunAdmissionResult:
    """Values for the original INSERT. An existing header grants no leader token."""

    mode: PayloadRunMode
    namespace: str | None
    inputs_json: str | None
    admission_hash: str | None
    existing: bool


def _result(admission: RunPayloadAdmission | AuditOnlyAdmission, existing: bool) -> RunAdmissionResult:
    if isinstance(admission, AuditOnlyAdmission):
        return RunAdmissionResult(PayloadRunMode.AUDIT_ONLY, None, None, None, existing)
    inputs = canonical_json((admission.staging.worker_id, admission.request_id, admission.input_roles))
    return RunAdmissionResult(admission.mode, admission.binding.namespace, inputs, admission.fingerprint(), existing)


def _writer(conn: Connection) -> RootTransaction:
    tx = conn.get_transaction()
    options = conn.get_execution_options()
    if tx is None or not tx.is_active or conn.invalidated or WRITE_INTENT_OPTION not in options or options[WRITE_INTENT_OPTION] is not True:
        raise PayloadAdmissionError("RUN admission requires the caller's write transaction")
    return tx


def _permit_state(conn: Connection, run_id: str, permit: RunStartPermitBinding | None) -> RunStartAdmissionState | None:
    row = conn.execute(select(permits).where(permits.c.run_id == run_id)).one_or_none()
    if row is None and permit is None:
        return None
    if row is None or permit != RunStartPermitBinding(row.run_id, row.permit_id, row.permit_epoch, row.subject_hash):
        raise PayloadAdmissionError("The RUN start permit does not match")
    return RunStartAdmissionState(row.state)


def _check_header(
    conn: Connection,
    run_id: str,
    result: RunAdmissionResult,
    permit: RunStartPermitBinding | None,
    admission: RunPayloadAdmission | AuditOnlyAdmission,
) -> None:
    run, seat = runs.c, seats.c
    row = conn.execute(
        select(
            run.payload_mode,
            run.payload_namespace,
            run.payload_inputs_json,
            run.payload_admission_hash,
            run.replay_from_run_id,
            run.status,
            run.completed_at,
            seat.leader_worker_id,
            seat.leader_epoch,
        )
        .join(seats, seat.run_id == run.run_id)
        .where(run.run_id == run_id)
    ).one_or_none()
    if (
        row is None
        or row.leader_epoch < 1
        or (not result.existing and row.leader_epoch != 1)
        or (row.payload_mode, row.payload_namespace, row.payload_inputs_json, row.payload_admission_hash)
        != (result.mode, result.namespace, result.inputs_json, result.admission_hash)
    ):
        raise PayloadAdmissionError("Missing or mismatched RUN payload header or seat")
    if isinstance(admission, RunPayloadAdmission):
        stage = admission.staging
        if (
            stage.run_id != run_id
            or stage.staging_permit != permit
            or row.replay_from_run_id != admission.source_run_id
            or admission.binding.namespace != PARENT_NAMESPACE
            or (permit is not None and permit_stage_identity(permit) != (admission.request_id, stage.worker_id))
        ):
            raise PayloadAdmissionError("RUN start identity or source differs")
        require_ready_registration_on(conn, admission.binding)
    state = _permit_state(conn, run_id, permit)
    cancelled = result.mode is PayloadRunMode.CANCELLED
    if permit is not None and (not result.existing or cancelled) and state is not RunStartAdmissionState.PREPARED:
        raise PayloadAdmissionError("New admission requires a PREPARED permit")
    if cancelled:
        active_workers = conn.scalar(select(workers.c.worker_id).where(workers.c.run_id == run_id, workers.c.status == "active").limit(1))
        if (
            row.status != RunStatus.INTERRUPTED
            or row.completed_at is None
            or row.leader_worker_id is not None
            or active_workers is not None
        ):
            raise PayloadAdmissionError("Cancellation must create a closed, vacant RUN")
    elif not result.existing:
        if row.status != RunStatus.RUNNING or row.completed_at is not None:
            raise PayloadAdmissionError("New run header must be open")
        active = conn.scalar(
            select(workers.c.worker_id).where(
                workers.c.run_id == run_id,
                workers.c.worker_id == row.leader_worker_id,
                workers.c.status == "active",
                workers.c.role == "leader",
            )
        )
        if active is None:
            raise PayloadAdmissionError("New RUN requires its first leader and active membership")

    if isinstance(admission, RunPayloadAdmission) and not cancelled:
        web = conn.scalar(select(attributions.c.run_id).where(attributions.c.run_id == run_id)) is not None
        if permit is not None and not web:
            raise PayloadAdmissionError("Web admission requires attribution")
        keys = {role.sha256 for role in admission.inputs}
        facts = membership_uses(
            namespace=admission.binding.namespace,
            owner_kind="RUN",
            owner_id=run_id,
            content=keys,
            supplied=keys,
            web_run=web,
        )
        if not result.existing:
            write_uses_on(conn, facts, new_run=True)
        elif recorded_on(conn, facts) != set(facts):
            raise PayloadAdmissionError("RUN admission lost its input evidence")


def _reject_early_commit(conn: Connection) -> None:
    rollback_failed_commit(conn)
    raise PayloadAdmissionError("Cannot commit an incomplete RUN admission")


@contextmanager
def admit_run_on(
    conn: Connection,
    *,
    run_id: str,
    admission: RunPayloadAdmission | AuditOnlyAdmission,
    permit: RunStartPermitBinding | None,
) -> Iterator[RunAdmissionResult]:
    """Commit the immutable input list with the original header and seat."""
    tx = _writer(conn)
    if conn.in_nested_transaction():
        raise PayloadAdmissionError("RUN admission requires a dedicated outer transaction")
    if type(run_id) is not str or not 1 <= len(run_id) <= 64:
        raise PayloadAdmissionError("Invalid run identity")
    if permit is not None and (type(permit) is not RunStartPermitBinding or permit.run_id != run_id):
        raise PayloadAdmissionError("Permit belongs to another RUN")
    lock_run_admission_on(conn, run_id)
    if isinstance(admission, RunPayloadAdmission):
        if admission.staging.run_id != run_id or admission.staging.staging_permit != permit:
            raise PayloadAdmissionError("Expected the exact RUN and start permit")
        if admission.source_run_id is not None and conn.dialect.name == "postgresql":
            # The new header shares its parent's key. Take that before the namespace,
            # as an export of the parent does.
            conn.execute(select(runs.c.run_id).where(runs.c.run_id == admission.source_run_id).with_for_update(read=True, key_share=True))
        recheck_payload_binding(conn, admission.binding)
    elif type(admission) is not AuditOnlyAdmission or permit is not None:
        raise PayloadAdmissionError("Expected a typed RUN admission")
    existing = conn.scalar(select(runs.c.run_id).where(runs.c.run_id == run_id)) is not None
    result = _result(admission, existing)
    event.listen(conn, "commit", _reject_early_commit)
    try:
        if existing:
            _check_header(conn, run_id, result, permit, admission)
        elif isinstance(admission, RunPayloadAdmission) and admission.source_run_id is not None:
            _source_on(conn, admission.binding, admission.source_run_id)
        yield result
        if _writer(conn) is not tx or conn.in_nested_transaction():
            raise PayloadAdmissionError("RUN admission lost its creating transaction")
        if not existing:
            _check_header(conn, run_id, result, permit, admission)
        if isinstance(admission, RunPayloadAdmission) and admission.source_run_id is not None:
            inherit_on(conn, admission.binding, run_id, admission.source_run_id, existing=existing)
    except BaseException:
        if tx.is_active:
            tx.rollback()
        raise
    finally:
        event.remove(conn, "commit", _reject_early_commit)


def matches_admission_on(
    conn: Connection,
    *,
    run_id: str,
    admission: RunPayloadAdmission | AuditOnlyAdmission,
    permit: RunStartPermitBinding | None,
) -> bool:
    try:
        _check_header(conn, run_id, _result(admission, True), permit, admission)
        if isinstance(admission, RunPayloadAdmission) and admission.source_run_id is not None:
            inherit_on(conn, admission.binding, run_id, admission.source_run_id, existing=True)
    except PayloadAdmissionError:
        return False
    return True


def load_admission_on(conn: Connection, binding: PayloadBinding, run_id: str) -> RunPayloadAdmission:
    """Recover the original request, including an explicit empty selection."""
    row = conn.execute(
        select(runs.c.payload_inputs_json, runs.c.payload_mode, runs.c.replay_from_run_id).where(runs.c.run_id == run_id)
    ).one()
    worker, request, roles = json.loads(row.payload_inputs_json)
    p = conn.execute(select(permits).where(permits.c.run_id == run_id)).one_or_none()
    permit = None if p is None else RunStartPermitBinding(run_id, p.permit_id, p.permit_epoch, p.subject_hash)
    stage = PayloadAuthority(run_id, worker, None, staging_permit=permit)
    admission = RunPayloadAdmission(
        binding,
        stage,
        request,
        tuple(PayloadAssociation(*role) for role in roles),
        PayloadRunMode(row.payload_mode),
        row.replay_from_run_id,
    )
    _check_header(conn, run_id, _result(admission, True), permit, admission)
    return admission
