"""Checkpoint takeover must bind payload work to the winner's actual seat."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.cli_payload import payload_policy
from elspeth.contracts import CheckpointDraft, NodeType, ResumePoint, RunStatus
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.config import PayloadStoreSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import (
    payload_namespaces_table,
    payload_uses_table,
    run_coordination_events_table,
    run_coordination_table,
    run_start_admissions_table,
    runs_table,
)
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator
from tests.fixtures.landscape import leader_token_for, make_factory, register_test_node
from tests.fixtures.run_payload_admission import WEB_POLICY, active_run_payload, completed_source, promoted, staged
from tests.fixtures.stores import MockPayloadStore


def _interrupt(db: LandscapeDB, manager: CheckpointManager, run_id: str) -> ResumePoint:
    factory = make_factory(db)
    token = leader_token_for(db, run_id)
    source_id = register_test_node(factory.data_flow, run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
    factory.run_lifecycle.record_run_source(
        source_node_id=source_id,
        source_name="primary",
        plugin_name="source",
        config_hash="a" * 64,
        lifecycle_state="exhausted",
        source_schema_json='{"title":"Primary"}',
        schema_contract=SchemaContract(mode="OBSERVED", fields=(), locked=True),
        coordination_token=token,
    )
    checkpoint = manager.create_checkpoint(
        draft=CheckpointDraft(run_id=run_id, sequence_number=1, upstream_topology_hash="a" * 64),
        coordination_token=token,
    )
    factory.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=token)
    factory.run_coordination.release_seat(token=token)
    return ResumePoint(checkpoint=checkpoint, sequence_number=checkpoint.sequence_number)


def _image(db: LandscapeDB) -> dict[str, list[tuple[object, ...]]]:
    with db.connection() as conn:
        return {
            table.name: [tuple(row) for row in conn.execute(select(table))]
            for table in (
                runs_table,
                run_coordination_table,
                run_coordination_events_table,
                run_start_admissions_table,
                payload_namespaces_table,
                payload_uses_table,
            )
        }


@pytest.mark.parametrize("mismatch", ["wrong-root", "ephemeral", "audit-only"])
def test_payload_identity_refusal_precedes_takeover(tmp_path: Path, mismatch: str) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        manager = CheckpointManager(db)
        if mismatch == "audit-only":
            make_factory(db).run_lifecycle.begin_run({}, "v1", run_id="resume")
        else:
            active_run_payload(db, tmp_path / "payloads", "resume")
        point = _interrupt(db, manager, "resume")
        coordinator = Orchestrator(db, checkpoint_manager=manager)._resume_coordinator
        supplied = MockPayloadStore() if mismatch == "ephemeral" else FilesystemPayloadStore(tmp_path / "other")
        before = _image(db)
        with pytest.raises(PayloadBindingError if mismatch == "wrong-root" else PayloadAdmissionError):
            coordinator.reconstruct_resume_state(point, supplied, check_coordination_latch=None)
        assert _image(db) == before
        if isinstance(supplied, FilesystemPayloadStore):
            assert list(supplied.base_path.iterdir()) == []


@pytest.mark.parametrize("executing", [False, True])
def test_checkpoint_resume_requires_an_executing_permit(tmp_path: Path, executing: bool) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        manager = CheckpointManager(db)
        permit = RunStartPermitBinding("permitted", "permit", 1, "d" * 64)
        stage = staged(db, tmp_path, run_id=permit.run_id, permit=permit)
        digest = stage.store.store(b"original Web input")
        payload = stage.admission
        promoted(stage, permit=permit)
        if executing:
            RunStartAdmissionRepository(db).mark_executing(permit, coordination_token=leader_token_for(db, permit.run_id))
        point = _interrupt(db, manager, permit.run_id)
        coordinator = Orchestrator(db, checkpoint_manager=manager)._resume_coordinator
        store = FilesystemPayloadStore(payload.binding.root)
        if not executing:
            before = _image(db)
            with pytest.raises(PayloadAdmissionError, match="executable run"):
                coordinator.reconstruct_resume_state(point, store, check_coordination_latch=None)
            assert _image(db) == before
            return
        plan = PayloadDependencyPlan.from_graph(ExecutionGraph())
        settings = PayloadStoreSettings(base_path=payload.binding.root, shared=True)
        policy = payload_policy(settings, continuation=(db, permit.run_id))
        state = coordinator.reconstruct_resume_state(
            point, store, payload_dependencies=plan, payload_policy=policy, check_coordination_latch=None
        )
        token = state.coordination_token
        assert token is not None
        try:
            active = state.factory.payload_store
            assert isinstance(active, RunPayloadStore)
            assert active.authority.token == token
            assert active.dependencies is plan
            assert active.policy == replace(
                RunPayloadPolicy.for_storage(shared=True),
                read_user_id=WEB_POLICY.read_user_id,
                read_auth_provider_type=WEB_POLICY.read_auth_provider_type,
                continuation_run_id=permit.run_id,
            )
            assert active.retrieve(digest) == b"original Web input"
        finally:
            state.factory.run_coordination.release_seat(token=token)


@pytest.mark.parametrize("inherited", [False, True])
def test_missing_content_stops_recovery(tmp_path: Path, inherited: bool) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        if inherited:
            completed_source(db, tmp_path, payloads=1)
        stage = staged(db, tmp_path, run_id="resume", source_run_id="origin" if inherited else None)
        if not inherited:
            stage.store.store(b"input")
        # Build an incomplete header in this disposable database without rewriting retained uses.
        from elspeth.core.canonical import canonical_json
        from elspeth.core.payload_ledger.admission import RunAdmissionResult
        from tests.helpers.payload_headers import _header, _seat

        admission = stage.admission
        inputs = canonical_json((admission.staging.worker_id, admission.request_id, admission.input_roles))
        header = RunAdmissionResult(admission.mode, admission.binding.namespace, inputs, admission.fingerprint(), False)
        repo = make_factory(db).run_coordination
        with db.write_connection() as conn:
            _header(conn, header, permit=None, run_id="resume", replay_from_run_id=admission.source_run_id)
            token = _seat(conn, repo, run_id="resume")
        with pytest.raises(PayloadAdmissionError, match=r"input evidence|inherited payload"):
            RunPayloadStore.resume(db, binding=stage.store.binding, token=token)


def test_resume_rebinds_and_fences_displaced_worker(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        manager = CheckpointManager(db)
        original = active_run_payload(db, tmp_path / "payloads", "resume")
        digest = original.store(b"kept")
        point = _interrupt(db, manager, "resume")
        coordinator = Orchestrator(db, checkpoint_manager=manager)._resume_coordinator
        state = coordinator.reconstruct_resume_state(point, FilesystemPayloadStore(original.binding.root), check_coordination_latch=None)
        token = state.coordination_token
        assert token is not None and token.leader_epoch == 2
        try:
            active = state.factory.payload_store
            assert isinstance(active, RunPayloadStore)
            assert active.binding == original.binding
            assert active.retrieve(digest) == b"kept"
            assert active.authority.token == token
            assert active.authority.worker_id != original.authority.worker_id
            with pytest.raises(PayloadAuthorityError):
                original.store(b"late")
        finally:
            state.factory.run_coordination.release_seat(token=token)
