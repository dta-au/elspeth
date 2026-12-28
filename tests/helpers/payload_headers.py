"""Compose a header on a caller-owned transaction for rollback and fencing tests."""

from sqlalchemy import Connection

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import CANONICAL_VERSION, stable_hash
from elspeth.contracts.payload_admission import RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import run_attributions_table, run_start_admissions_table, runs_table
from elspeth.core.payload_ledger.admission import RunAdmissionResult, admit_run_on
from tests.fixtures.run_payload_admission import _PERMIT, _RUN, WEB_POLICY


def _header(
    conn: Connection,
    result: RunAdmissionResult | None,
    *,
    permit: RunStartPermitBinding | None = _PERMIT,
    run_id: str = _RUN,
    replay_from_run_id: str | None = None,
) -> None:
    """Write the run and its Web attribution on the caller's admission transaction."""
    now = read_landscape_decision_time(conn)
    cancelled = result is not None and result.mode is PayloadRunMode.CANCELLED
    conn.execute(
        runs_table.insert().values(
            run_id=run_id,
            run_mode="replay" if replay_from_run_id is not None else "live",
            replay_from_run_id=replay_from_run_id,
            started_at=now,
            completed_at=now if cancelled else None,
            config_hash=stable_hash({}),
            settings_json="{}",
            rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
            canonical_version=CANONICAL_VERSION,
            status=RunStatus.INTERRUPTED if cancelled else RunStatus.RUNNING,
            openrouter_catalog_sha256="b" * 64,
            openrouter_catalog_source="bundled",
            payload_namespace=result.namespace if result is not None else None,
            payload_inputs_json=result.inputs_json if result is not None else None,
            payload_mode=result.mode if result is not None else PayloadRunMode.AUDIT_ONLY,
            payload_admission_hash=result.admission_hash if result is not None else None,
        )
    )
    if permit is not None:
        conn.execute(
            run_attributions_table.insert().values(
                run_id=run_id,
                recorded_at=now,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
            )
        )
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


def admit_header_on(conn: Connection, coordination: RunCoordinationRepository, admission: RunPayloadAdmission) -> CoordinationToken | None:
    stage = admission.staging
    with admit_run_on(conn, run_id=stage.run_id, admission=admission, permit=stage.staging_permit) as result:
        assert not result.existing
        _header(conn, result, permit=stage.staging_permit, run_id=stage.run_id, replay_from_run_id=admission.source_run_id)
        if result.mode is PayloadRunMode.CANCELLED:
            coordination.register_cancelled_run_on(conn, run_id=stage.run_id)
            return None
        return _seat(conn, coordination, run_id=stage.run_id)
