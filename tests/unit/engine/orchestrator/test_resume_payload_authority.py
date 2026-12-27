"""Checkpoint takeover must bind payload work to the winner's actual seat."""

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from elspeth.contracts import CheckpointDraft, NodeType, ResumePoint, RunStatus
from elspeth.contracts.payload_admission import ClaimRequest, PayloadAdmissionError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    payload_attempts_table,
    payload_holders_table,
    payload_namespaces_table,
    run_coordination_events_table,
    run_coordination_table,
    run_start_admissions_table,
    runs_table,
)
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.permit import stage_for_permit
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator
from tests.fixtures.landscape import leader_token_for, make_factory, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload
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
                payload_holders_table,
                payload_attempts_table,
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
        payload = stage_for_permit(db, root=tmp_path / "payloads", permit=permit).admission
        make_factory(db).run_lifecycle.begin_run({}, "v1", run_id=permit.run_id, run_start_permit=permit, payload_admission=payload)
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
        policy = RunPayloadPolicy.for_storage(shared=True)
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
            assert active.policy is policy
        finally:
            state.factory.run_coordination.release_seat(token=token)


@pytest.mark.parametrize("pending", [False, True])
def test_resume_rebinds_the_generation_and_invalidates_displaced_claims(tmp_path: Path, pending: bool) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        manager = CheckpointManager(db)
        original = active_run_payload(db, tmp_path / "payloads", "resume")
        attempt_id = uuid4().hex
        if pending:
            with db.write_connection() as conn:
                claim_on(conn, original.binding, original.authority, attempt_id=attempt_id, members=(ClaimRequest("d" * 64, True),))
        point = _interrupt(db, manager, "resume")
        coordinator = Orchestrator(db, checkpoint_manager=manager)._resume_coordinator
        state = coordinator.reconstruct_resume_state(point, FilesystemPayloadStore(original.binding.root), check_coordination_latch=None)
        token = state.coordination_token
        assert token is not None and token.leader_epoch == 2
        try:
            active = state.factory.payload_store
            assert isinstance(active, RunPayloadStore)
            assert active.binding == original.binding
            assert active.authority.holder == original.authority.holder
            assert active.authority.token == token
            assert active.authority.worker_id != original.authority.worker_id
            if pending:
                with db.connection() as conn:
                    attempts = payload_attempts_table.c
                    state_after = conn.execute(select(attempts.state).where(attempts.attempt_id == attempt_id)).scalar_one()
                    assert state_after == PayloadAttemptState.INVALIDATED
        finally:
            state.factory.run_coordination.release_seat(token=token)
