"""Real staged and activated payloads for run tests."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import NodeType, ReproducibilityGrade, RunMode, RunStatus
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.payload_admission import RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadAssociation
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import RunSourceLifecycleState, payload_uses_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.permit import cancellation_for_permit, stage_for_permit
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.fixtures.landscape import leader_token_for, make_factory, register_test_node

_RUN = "admission"
_PERMIT = RunStartPermitBinding(_RUN, "issued", 3, "a" * 64)
WEB_POLICY = RunPayloadPolicy(read_user_id="user-1", read_auth_provider_type="local")


def reserve_run_payload(db: LandscapeDB, root: Path, run_id: str) -> RunPayloadAdmission:
    """An explicit empty input list is part of the request, including on retry."""
    return RunPayloadContext.stage(db, root=root, run_id=run_id).admission


def staged(
    db: LandscapeDB,
    tmp_path: Path,
    *,
    run_id: str = _RUN,
    permit: RunStartPermitBinding | None = None,
    policy: RunPayloadPolicy | None = None,
    source_run_id: str | None = None,
    expected_blobs: tuple[PayloadAssociation, ...] = (),
) -> RunPayloadContext:
    root = tmp_path / "payload"
    if permit is None:
        assert not expected_blobs
        return RunPayloadContext.stage(db, root=root, run_id=run_id, policy=policy, source_run_id=source_run_id)
    assert permit.run_id == run_id and source_run_id is None
    return stage_for_permit(db, root=root, permit=permit, expected_blobs=expected_blobs, policy=policy or WEB_POLICY)


def promoted(
    context: RunPayloadContext,
    *,
    permit: RunStartPermitBinding | None = None,
    leader_worker_id: str | None = None,
    mode: RunMode = RunMode.LIVE,
) -> CoordinationToken:
    policy = context.store.policy
    make_factory(context.db, payload_store=context.store).run_lifecycle.begin_run(
        {},
        CANONICAL_VERSION,
        run_id=context.run_id,
        leader_worker_id=leader_worker_id,
        payload_admission=context.admission,
        payload_policy=policy,
        run_start_permit=permit,
        initiated_by_user_id=policy.read_user_id,
        auth_provider_type=policy.read_auth_provider_type,
        run_mode=mode,
        replay_from_run_id=context.store.source_run_id,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )
    return leader_token_for(context.db, context.run_id)


_BODY = b"staged blob"
_FIRST = PayloadAssociation("web_blob:first", sha256(_BODY).hexdigest(), True)
_TWIN = replace(_FIRST, field_name="web_blob:second")
_OTHER = PayloadAssociation("web_blob:third", sha256(b"third").hexdigest(), True)


def stage_blobs(
    db: LandscapeDB,
    root: Path,
    permit: RunStartPermitBinding,
    blobs: tuple[tuple[str, bytes], ...],
    *,
    policy: RunPayloadPolicy = WEB_POLICY,
) -> RunPayloadContext:
    roles = tuple(PayloadAssociation(f"web_blob:{name}", sha256(data).hexdigest(), True) for name, data in blobs)
    context = stage_for_permit(db, root=root, permit=permit, policy=policy, expected_blobs=roles)
    if not context.admission.inputs:
        for role, (_, data) in zip(roles, blobs, strict=True):
            assert context.store.store_as(data, field_name=role.field_name, critical=role.critical) == role.sha256
    assert {r for r in context.admission.inputs if r.field_name.startswith("web_blob:")} == set(roles)
    return context


def cancel_permit(
    db: LandscapeDB, root: Path, permit: RunStartPermitBinding, *, policy: RunPayloadPolicy = WEB_POLICY
) -> RunPayloadAdmission:
    admission = cancellation_for_permit(db, root=root, permit=permit, policy=policy)
    run = make_factory(db).run_lifecycle.materialize_cancelled_permit(
        permit,
        {},
        CANONICAL_VERSION,
        payload_admission=admission,
        initiated_by_user_id=policy.read_user_id,
        auth_provider_type=policy.read_auth_provider_type,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )
    assert run.status is RunStatus.INTERRUPTED
    return admission


def active_run_payload(
    db: LandscapeDB,
    root: Path,
    run_id: str,
    *,
    leader_worker_id: str | None = None,
    dependencies: PayloadDependencyPlan | None = None,
    policy: RunPayloadPolicy | None = None,
) -> RunPayloadStore:
    """Admit one run and return its current leader's payload store."""
    stage = RunPayloadContext.stage(db, root=root, run_id=run_id, policy=policy)
    return stage.activate(token=promoted(stage, leader_worker_id=leader_worker_id), dependencies=dependencies)


def finish_run(
    store: RunPayloadStore,
    *,
    grade: ReproducibilityGrade | None = ReproducibilityGrade.REPLAY_REPRODUCIBLE,
    status: RunStatus = RunStatus.COMPLETED,
) -> None:
    leader = store.authority.token
    assert leader is not None
    factory = make_factory(store.db, payload_store=store)
    factory.run_lifecycle.complete_run(status, coordination_token=leader, reproducibility_grade=grade)
    factory.run_coordination.release_seat(token=leader)


def completed_source(
    db: LandscapeDB,
    path: Path,
    *,
    payloads: int,
    run_id: str = "origin",
    grade: ReproducibilityGrade = ReproducibilityGrade.REPLAY_REPRODUCIBLE,
) -> None:
    source = staged(db, path, run_id=run_id)
    for number in range(payloads):
        source.store.store_as(f"source payload {number}".encode(), field_name=f"input_{number}", critical=True)
    finish_run(source.activate(token=promoted(source)), grade=grade)


def _admit(db: LandscapeDB, root: Path, run_id: str, data: bytes) -> str:
    context = RunPayloadContext.stage(db, root=root, run_id=run_id)
    key = context.store.store_as(data, field_name="test", critical=True)
    context.activate(token=promoted(context))
    return key


def begin_run_with_verified_file(
    db: LandscapeDB,
    factory: RecorderFactory,
    *,
    root: Path,
    permit: RunStartPermitBinding,
    source_state: RunSourceLifecycleState,
    policy: RunPayloadPolicy = WEB_POLICY,
) -> tuple[CoordinationToken, Path]:
    """Stop an executing Web run after verified I/O, before the owner transaction."""
    stage = stage_for_permit(db, root=root, permit=permit, policy=policy)
    owner = promoted(stage, permit=permit)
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
    store = stage.activate(token=owner)
    data = f"interrupted:{permit.run_id}".encode()
    digest = sha256(data).hexdigest()
    store.verify((digest,), content={digest: data})
    path = store.binding.root / digest[:2] / digest
    assert path.read_bytes() == data
    u = payload_uses_table.c
    with db.read_only_connection() as conn:
        assert not conn.execute(select(u.digest).where(u.owner_kind == "RUN", u.owner_id == permit.run_id, u.digest == digest)).all()
    return owner, path
