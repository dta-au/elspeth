"""Real staged and activated payloads for run tests."""

from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import NodeType
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.payload_admission import ClaimRequest, PendingAttempt, RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.core.payload_ledger.admission import resolve_run_authority_on
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.permit import stage_for_permit
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.fixtures.landscape import leader_token_for, make_factory, register_test_node


def reserve_run_payload(db: LandscapeDB, root: Path, run_id: str, *, cancellation_id: str | None = None) -> RunPayloadAdmission:
    """Stage one empty run manifest. Reuse the returned request for an exact retry."""
    admission = RunPayloadContext.stage(db, root=root, run_id=run_id).admission
    if cancellation_id is None:
        return admission
    return replace(admission, mode=PayloadRunMode.CANCELLED, cancellation_id=cancellation_id)


def active_run_payload(
    db: LandscapeDB,
    root: Path,
    run_id: str,
    *,
    leader_worker_id: str | None = None,
    dependencies: PayloadDependencyPlan | None = None,
) -> RunPayloadStore:
    """Admit one run and return its current leader's payload store."""
    stage = RunPayloadContext.stage(db, root=root, run_id=run_id)
    make_factory(db, payload_store=stage.store).run_lifecycle.begin_run(
        {},
        CANONICAL_VERSION,
        run_id=run_id,
        leader_worker_id=leader_worker_id,
        payload_admission=stage.admission,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )
    return stage.activate(token=leader_token_for(db, run_id), dependencies=dependencies)


def begin_run_with_pending_payload(
    db: LandscapeDB,
    factory: RecorderFactory,
    *,
    root: Path,
    permit: RunStartPermitBinding,
    source_state: RunSourceLifecycleState,
) -> tuple[CoordinationToken, PendingAttempt]:
    """Start permitted execution and commit one payload claim under its current leader."""
    payload = stage_for_permit(db, root=root, permit=permit).admission
    factory.run_lifecycle.begin_run(
        {},
        CANONICAL_VERSION,
        run_id=permit.run_id,
        run_start_permit=permit,
        payload_admission=payload,
        openrouter_catalog_sha256="a" * 64,
        openrouter_catalog_source="bundled",
    )
    owner = leader_token_for(db, permit.run_id)
    source = register_test_node(factory.data_flow, permit.run_id, "source", node_type=NodeType.SOURCE, plugin_name="csv")
    RunStartAdmissionRepository(db).mark_executing(permit, coordination_token=owner)
    factory.run_lifecycle.record_run_source(
        source_node_id=source,
        source_name="primary",
        plugin_name="csv",
        config_hash="c" * 64,
        lifecycle_state=source_state,
        coordination_token=owner,
    )
    with db.write_connection() as conn:
        authority = resolve_run_authority_on(conn, payload.binding, token=owner)
        pending = claim_on(conn, payload.binding, authority, attempt_id=uuid4().hex, members=(ClaimRequest("a" * 64, True),))
    return owner, pending
