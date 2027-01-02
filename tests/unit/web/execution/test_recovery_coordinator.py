"""Terminal handoff preserves engine truth and atomically commits its event."""

import asyncio
import errno
import sqlite3
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import delete, select
from sqlalchemy.pool import StaticPool
from structlog.testing import capture_logs

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.provisioning import PayloadProvisioningError
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.execution.recovery import RecoveryObservation, project_terminal
from elspeth.web.execution.settlement import RecoveryDeferralCause, RunRecoveryDeferred
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import run_events_table
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.session_fences import seed_live_operation_context
from tests.helpers.session_store_errors import busy_store, refused, sqlite_engine, undecodable_text
from tests.helpers.start_permits import store_issued_permit
from tests.unit.web.blobs.test_service import _seed_active_run
from tests.unit.web.blobs.test_service_fencing import _insert_session
from tests.unit.web.execution.test_run_accounting_schemas import _fanout_accounting

execution_fixture = execution_custody.execution_fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status", ["pending", "running"])
async def test_terminal_recovery_preserves_completed_and_emits_once(initial_status):
    engine = create_session_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    initialize_session_schema(engine)
    sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session_id = _insert_session(engine)
    compose = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.COMPOSE)
    run_id = UUID(
        await _seed_active_run(
            engine,
            session_id,
            session_operation_context=compose,
            status=initial_status,
            source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
        )
    )
    execute = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.EXECUTE)
    observation = RecoveryObservation(RunStatus.COMPLETED, False, _fanout_accounting())
    run = await sessions.get_run(run_id)
    sessions.session_operation_authority.mutate(execute, lambda tx: project_terminal(tx, run=run, observation=observation))
    completed = await sessions.get_run(run_id)
    assert completed.status == "completed"
    assert completed.landscape_run_id == str(run_id)
    assert completed.rows_processed == 1
    assert completed.rows_succeeded == 9323
    sessions.session_operation_authority.mutate(execute, lambda tx: project_terminal(tx, run=completed, observation=observation))
    with engine.connect() as connection:
        events = connection.execute(select(run_events_table).where(run_events_table.c.run_id == str(run_id))).all()
    assert len(events) == 1
    assert events[0].event_type == "completed"
    assert events[0].data["status"] == "completed"
    # Reproduce the ordinary worker's status-before-event crash seam.
    with engine.begin() as connection:
        connection.execute(delete(run_events_table).where(run_events_table.c.run_id == str(run_id)))
    sessions.session_operation_authority.mutate(execute, lambda tx: project_terminal(tx, run=completed, observation=observation))
    with engine.connect() as connection:
        repaired = connection.execute(select(run_events_table).where(run_events_table.c.run_id == str(run_id))).all()
    assert len(repaired) == 1
    assert repaired[0].event_type == "completed"
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live_leader,dispatch_accepts,rebind_refused", [(True, False, False), (False, True, False), (False, False, False), (False, False, True)]
)
async def test_live_seat_defers_and_dispatch_transfers_only_on_acceptance(
    monkeypatch, tmp_path, execution_fixture: ExecutionTestCustody, live_leader, dispatch_accepts, rebind_refused
):
    from unittest.mock import ANY, AsyncMock, Mock, patch
    from uuid import uuid4

    from elspeth.web.blobs.service import BlobServiceImpl
    from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
    from elspeth.web.coordination.lifecycle import SessionOperationLease
    from elspeth.web.coordination.repository import _composer_liveness_proof, _RepositoryRunMutations
    from elspeth.web.execution import recovery as recovery_module
    from elspeth.web.execution.recovery import RunRecoveryCoordinator
    from elspeth.web.sessions.protocol import SessionOperationAuthority
    from tests.unit.web.execution.test_session_operation_lease import _execution_service

    session_id = uuid4()
    observed = execution_fixture.observe_authority(session_id)
    engine = observed.authority._engine
    compose = observed.authority.acquire(
        session_id=session_id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="recovery-seed",
        lease_seconds=30,
    )
    try:
        run_id = UUID(
            await _seed_active_run(
                engine,
                session_id,
                session_operation_context=compose,
                status="running",
                source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
            )
        )
    finally:
        observed.authority.release(compose)
    with engine.begin() as connection:
        store_issued_permit(connection, str(run_id))
    actual_sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    run = await actual_sessions.get_run(run_id)
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=run)
    sessions.session_operation_authority = observed.authority
    sessions.session_operation_owner_instance_id = "recoverer"
    sessions.session_operation_lease_seconds = 30
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    recover_run = AsyncMock(spec=execution.recover_run)
    monkeypatch.setattr(execution, "recover_run", recover_run)
    original_acquire = SessionOperationLease.acquire
    acquired = []

    async def observe_acquire(cls, authority: SessionOperationAuthority, **kwargs):
        lease = await original_acquire(authority, **kwargs)
        execution_fixture.track_route_lease(lease)
        acquired.append(lease)
        return lease

    monkeypatch.setattr(SessionOperationLease, "acquire", classmethod(observe_acquire))
    monkeypatch.setattr(
        recovery_module,
        "observe_run",
        Mock(spec=recovery_module.observe_run, return_value=RecoveryObservation(RunStatus.RUNNING, live_leader, None)),
    )
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url="sqlite://", create_tables=False
    )
    from contextlib import nullcontext

    from elspeth.web.sessions.models import runs_table, session_operation_fences_table

    with engine.connect() as connection:
        original_binding = connection.execute(
            select(runs_table.c.owner_instance_id, runs_table.c.owner_epoch, runs_table.c.owner_lease_expires_at).where(
                runs_table.c.id == str(run_id)
            )
        ).one()
    assert tuple(original_binding) == (None, None, None)
    dispatch_bindings = []

    async def observe_dispatch(dispatched_run, dispatched_lease, *, resume_existing, settle_envelope_refusal):
        assert dispatched_run is run and dispatched_lease is acquired[0]
        assert resume_existing is True
        with engine.connect() as connection:
            active_run_binding = connection.execute(
                select(runs_table.c.owner_instance_id, runs_table.c.owner_epoch, runs_table.c.owner_lease_expires_at).where(
                    runs_table.c.id == str(run_id)
                )
            ).one()
            active_fence = connection.execute(
                select(
                    session_operation_fences_table.c.operation_id,
                    session_operation_fences_table.c.lease_token,
                    session_operation_fences_table.c.owner_instance_id,
                    session_operation_fences_table.c.operation_epoch,
                    session_operation_fences_table.c.lease_expires_at,
                    session_operation_fences_table.c.released_at,
                ).where(session_operation_fences_table.c.session_id == str(session_id))
            ).one()
        assert active_fence.released_at is None
        assert active_fence.operation_id == dispatched_lease.context.fence.operation_id
        assert active_fence.lease_token == dispatched_lease.context.fence.lease_token
        assert tuple(active_run_binding) == (
            active_fence.owner_instance_id,
            active_fence.operation_epoch,
            active_fence.lease_expires_at,
        )
        assert active_run_binding.owner_instance_id == "recoverer"
        assert active_run_binding.owner_epoch == dispatched_lease.context.fence.operation_epoch
        dispatch_bindings.append(tuple(active_run_binding))
        return dispatch_accepts

    recover_run.side_effect = observe_dispatch
    rebind_fault = SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)
    rebind_control = (
        patch.object(_RepositoryRunMutations, "rebind_run_ownership", side_effect=rebind_fault) if rebind_refused else nullcontext(None)
    )
    with rebind_control as rebind, patch.object(observed.authority, "mutate", wraps=observed.authority.mutate) as mutate:
        await coordinator.recover()
        # The lease proof, then the start permit's read and the rebind.
        assert len(mutate.call_args_list) == (1 if live_leader else 3)
        guard_context, guard_callback = mutate.call_args_list[0].args
        assert guard_context.operation_kind is SessionOperationKind.EXECUTE
        assert guard_callback is _composer_liveness_proof
        if rebind_refused:
            assert rebind is not None
            rebind.assert_called_once_with(run_id=run.id)
        if live_leader or rebind_refused:
            assert dispatch_bindings == []
            with engine.connect() as connection:
                current_binding = connection.execute(
                    select(runs_table.c.owner_instance_id, runs_table.c.owner_epoch, runs_table.c.owner_lease_expires_at).where(
                        runs_table.c.id == str(run_id)
                    )
                ).one()
            assert current_binding == original_binding
    assert len(acquired) == 1
    lease = acquired[0]
    if live_leader or rebind_refused:
        recover_run.assert_not_awaited()
    else:
        assert len(dispatch_bindings) == 1
        with engine.connect() as connection:
            rebound = connection.execute(
                select(runs_table.c.owner_instance_id, runs_table.c.owner_epoch, runs_table.c.owner_lease_expires_at).where(
                    runs_table.c.id == str(run_id)
                )
            ).one()
        assert tuple(rebound) == dispatch_bindings[0]
        assert rebound.owner_instance_id == "recoverer"
        assert rebound.owner_epoch == lease.context.fence.operation_epoch
        recover_run.assert_awaited_once_with(run, lease, resume_existing=True, settle_envelope_refusal=ANY)
    assert lease.closed is (live_leader or rebind_refused or not dispatch_accepts)


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.INTERRUPTED])
def test_stale_reconciliation_leader_refuses_before_projection(tmp_path, monkeypatch, status):
    """A takeover after acquisition cannot project or finalize web outputs."""
    import json
    from functools import partial
    from unittest.mock import ANY, Mock, call
    from uuid import uuid4

    from elspeth.contracts.coordination import mint_worker_id
    from elspeth.contracts.errors import RunLeadershipLostError
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.core.landscape.schema import metadata, run_coordination_events_table
    from elspeth.web.blobs.service import BlobServiceImpl
    from elspeth.web.coordination.lifecycle import SessionOperationLease
    from elspeth.web.execution.recovery import RunRecoveryCoordinator
    from elspeth.web.execution.service import ExecutionServiceImpl
    from elspeth.web.sessions.protocol import RunRecord
    from tests.fixtures.landscape import leader_token_for, make_factory

    landscape_url = f"sqlite:///{tmp_path / 'reconciliation.db'}"
    run = Mock(spec=RunRecord, id=uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    execution = Mock(spec=ExecutionServiceImpl)
    execution.recovery_payload_binding.side_effect = partial(ExecutionServiceImpl.recovery_payload_binding, execution)
    blobs = Mock(spec=BlobServiceImpl)
    lease = Mock(spec=SessionOperationLease)
    lease.guard_external_effect.side_effect = AssertionError("stale Landscape authority reached external effects")
    coordinator = RunRecoveryCoordinator(sessions, execution, blobs, landscape_url=landscape_url, create_tables=False)
    acquire = RunCoordinationRepository.acquire_reconciliation_leadership
    before = {}
    prior_event_seqs = set()

    with LandscapeDB.from_url(landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id=str(run.id))
        owner = leader_token_for(db, str(run.id))
        factory.run_lifecycle.complete_run(status, coordination_token=owner)
        factory.run_coordination.release_seat(token=owner)

        def supersede_before_return(repository, **kwargs):
            assert kwargs["payload_binding"] is None  # This fixture admitted an audit-only run.
            stale = acquire(repository, **kwargs)
            repository.release_seat(token=stale)
            acquire(
                repository,
                run_id=str(run.id),
                worker_id=mint_worker_id(str(run.id)),
                window_seconds=30,
                expected_status=status,
            )
            # Snapshot AFTER takeover: the stale invocation owes zero mutation,
            # including no release or extension of the successor's seat.
            with db.engine.connect() as connection:
                for table in metadata.sorted_tables:
                    if table is not run_coordination_events_table:
                        before[table.name] = connection.execute(select(table)).all()
                prior_event_seqs.update(connection.execute(select(run_coordination_events_table.c.seq)).scalars())
            return stale

        monkeypatch.setattr(RunCoordinationRepository, "acquire_reconciliation_leadership", supersede_before_return)
        loop = asyncio.new_event_loop()
        try:
            with pytest.raises(RunLeadershipLostError) as raised:
                coordinator._reconcile_resumable_terminal(run, status, lease, loop)
            assert raised.value.verb == "web_terminal_reconciliation"
        finally:
            loop.close()

        with db.engine.connect() as connection:
            for table in metadata.sorted_tables:
                if table is not run_coordination_events_table:
                    assert connection.execute(select(table)).all() == before[table.name], table.name
            additions = [row for row in connection.execute(select(run_coordination_events_table)).all() if row.seq not in prior_event_seqs]
        # The finally-arm release reifies its own refusal without masking the
        # projection fence error or touching the successor's authority.
        assert len(additions) == 2
        assert all(row.event_type == "fence_refusal" for row in additions)
        assert {json.loads(row.context_json)["verb"] for row in additions} == {"web_terminal_reconciliation", "release_seat"}
        assert sessions.mock_calls == []
        assert execution.mock_calls == [call.recovery_payload_binding(ANY, str(run.id))]
        assert blobs.mock_calls == []
        assert lease.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_after_discovery", [False, True])
async def test_archived_terminal_session_does_not_block_other_recovery(
    tmp_path, monkeypatch, execution_fixture: ExecutionTestCustody, archive_after_discovery
):
    """Archive before discovery or in its acquisition race; another run progresses."""
    from unittest.mock import AsyncMock

    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.web.blobs.service import BlobServiceImpl
    from elspeth.web.coordination.contracts import RecoveryRequiredReason, RunSagaState
    from elspeth.web.execution.recovery import RunRecoveryCoordinator
    from tests.unit.web.execution.test_session_operation_lease import _execution_service

    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))

    async def seed_run(*, completed):
        session_id = _insert_session(engine)
        compose = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.COMPOSE)
        run_id = UUID(
            await _seed_active_run(
                engine,
                session_id,
                session_operation_context=compose,
                status="pending",
                source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
            )
        )
        execute = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.EXECUTE)
        await sessions.update_run_status(run_id, "running", session_operation_context=execute)
        if completed:
            await sessions.update_run_status(run_id, "completed", landscape_run_id=str(run_id), session_operation_context=execute)
        sessions.session_operation_authority.release(execute)
        return await sessions.get_run(run_id)

    archived_run = await seed_run(completed=True)
    healthy_run = await seed_run(completed=False)
    discover = sessions.list_recoverable_run_records
    assert {run.id for run in await discover()} == {archived_run.id, healthy_run.id}
    if archive_after_discovery:

        async def discover_then_archive():
            candidates = await discover()
            await sessions.archive_session(archived_run.session_id)
            return candidates

        monkeypatch.setattr(sessions, "list_recoverable_run_records", discover_then_archive)
    else:
        await sessions.archive_session(archived_run.session_id)
        assert {run.id for run in await discover()} == {healthy_run.id}
    landscape_url = f"sqlite:///{tmp_path / 'landscape.db'}"
    with LandscapeDB.from_url(landscape_url):
        pass
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    recover_run = AsyncMock(spec=execution.recover_run, return_value=False)
    monkeypatch.setattr(execution, "recover_run", recover_run)
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url=landscape_url, create_tables=False
    )
    try:
        await coordinator.recover()
        healthy = await sessions.get_run(healthy_run.id)
        assert healthy.saga_state is RunSagaState.RECOVERY_REQUIRED
        assert healthy.recovery_required_reason is RecoveryRequiredReason.MISSING_BASELINE
        assert (await sessions.get_run(archived_run.id)).status == "completed"
        recover_run.assert_not_awaited()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_recovery_acquisition_reports_a_missing_fence_as_that_runs_failure(
    tmp_path, monkeypatch, execution_fixture: ExecutionTestCustody
):
    from unittest.mock import AsyncMock

    from elspeth.web.blobs.service import BlobServiceImpl
    from elspeth.web.execution.recovery import RunRecoveryCoordinator
    from elspeth.web.sessions.models import session_operation_fences_table
    from tests.unit.web.execution.test_session_operation_lease import _execution_service

    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session_id = _insert_session(engine)
    compose = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.COMPOSE)
    run_id = await _seed_active_run(
        engine,
        session_id,
        session_operation_context=compose,
        status="pending",
        source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
    )
    sessions.session_operation_authority.release(compose)
    discover = sessions.list_recoverable_run_records

    async def discover_then_corrupt():
        candidates = await discover()
        assert len(candidates) == 1
        with engine.begin() as connection:
            connection.execute(delete(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(session_id)))
        return candidates

    monkeypatch.setattr(sessions, "list_recoverable_run_records", discover_then_corrupt)
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    recover_run = AsyncMock(spec=execution.recover_run, return_value=False)
    monkeypatch.setattr(execution, "recover_run", recover_run)
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url="sqlite://", create_tables=False
    )
    try:
        with capture_logs() as logs:
            await coordinator.recover()
        assert _recovery_events(logs) == [("run_recovery_candidate_failed", str(run_id), "SessionOperationFenceLost")]
        recover_run.assert_not_awaited()
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route",
    [
        # Discriminators: a restore ahead of ``recover_run``'s checks changes ``order``.
        "admission-refused",
        "refusal-error",
        "admitted-drift",
        "admitted-no-settlement",
        "restore-error",
        # Pins, not discriminators: the same before and after the restore moved
        # into ``recover_run``. Governance on restores before admission (base's
        # order), through the first refusal handler; mid-read never restores.
        "governance-on-drift",
        "mid-read",
        # The pass observed no Landscape run; by the time recover_run refuses,
        # the run's Landscape record has ended. The refusal decision then
        # leaves it to the next pass and writes nothing (envelope site, and the
        # archived-session site with governance on).
        "admitted-ended-meanwhile",
        "archived-ended-meanwhile",
    ],
)
async def test_recovery_restores_an_envelope_only_after_admission(monkeypatch, tmp_path, execution_fixture: ExecutionTestCustody, route):
    """The real ``recover_run`` is the only envelope restore a recovered run reaches.

    Trained-operator mode. Governance off: an admission refusal (such as a
    disabled owner) is settled before any restore; an admitted run's envelope
    refusal selects the drift settlement, or, when it selects none, is recorded
    as recovery-required; an error at the restore or at the settling of a
    refusal is logged once for the run, and its lease closes without it. Governance on: the
    refusal at the first restore site selects the drift settlement with no
    admission. A run interrupted mid-read settles with no restore and no
    admission.
    """
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from elspeth.web.blobs.service import BlobServiceImpl
    from elspeth.web.coordination.contracts import RecoveryRequiredReason, StartPermitState
    from elspeth.web.coordination.lifecycle import SessionOperationLease
    from elspeth.web.execution import recovery as recovery_module
    from elspeth.web.execution import service as service_module
    from elspeth.web.execution.envelope import EnvelopeRecoveryReason, ExecutionEnvelopeRefused, RunExecutionInput
    from elspeth.web.execution.recovery import RunRecoveryCoordinator
    from elspeth.web.execution.settlement import MID_READ
    from elspeth.web.sessions.protocol import (
        RunStartPermitRecord,
        SessionOperationAuthority,
        SessionOperationMutationTransaction,
        SessionOperationRunMutations,
    )
    from tests.unit.web.execution.test_session_operation_lease import _execution_service

    session_id = uuid4()
    observed = execution_fixture.observe_authority(session_id)
    engine = observed.authority._engine
    compose = observed.authority.acquire(
        session_id=session_id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="recovery-seed",
        lease_seconds=30,
    )
    try:
        run_id = UUID(
            await _seed_active_run(
                engine,
                session_id,
                session_operation_context=compose,
                status="running" if route == "mid-read" else "pending",
                source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
            )
        )
    finally:
        observed.authority.release(compose)
    with engine.begin() as connection:
        store_issued_permit(connection, str(run_id))
    actual_sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    run = await actual_sessions.get_run(run_id)
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=run)
    sessions.has_run_events = AsyncMock(spec=SessionServiceImpl.has_run_events, return_value=False)
    sessions.get_run_execution_input = AsyncMock(spec=SessionServiceImpl.get_run_execution_input, return_value=Mock(spec=RunExecutionInput))
    sessions.session_operation_authority = observed.authority
    sessions.session_operation_owner_instance_id = "recoverer"
    sessions.session_operation_lease_seconds = 30
    execution, execution_sessions, executor = _execution_service(asyncio.get_running_loop(), execution_fixture)
    order: list[str] = []

    async def assess(run_uuid, *, session_operation_context, approval=None):
        order.append("admission")
        state = StartPermitState.REFUSED if route in {"admission-refused", "refusal-error"} else StartPermitState.START_PERMITTED
        return RunStartPermitRecord(
            run_id=str(run_uuid),
            state=state,
            permit_id=None,
            permit_epoch=None,
            subject_hash=None,
            issued_at=None,
            cancelled_at=None,
        )

    async def restore(*args, **kwargs):
        order.append("restore")
        if route == "restore-error":
            raise RuntimeError("package metadata damaged")
        if route in {"admitted-no-settlement", "admitted-ended-meanwhile"}:
            # Selects no settlement, so the callback returns False.
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE)
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED)

    if route in {"governance-on-drift", "archived-ended-meanwhile"}:
        monkeypatch.setattr(execution._settings, "workflow_governance", "on")
    execution_sessions.assess_run_start_admission.side_effect = assess
    execution_sessions.get_session.return_value = SimpleNamespace(
        archived_at=datetime.now(UTC) if route == "archived-ended-meanwhile" else None, user_id="owner", auth_provider_type="local"
    )
    # The refusal decision reads the same run record recovery selected.
    execution_sessions.get_run.return_value = run
    monkeypatch.setattr(execution, "_restore_admitted_run", AsyncMock(spec=execution._restore_admitted_run, side_effect=restore))
    # The real settling, on an audit store whose opening fails, or a double.
    admission_refusal = AsyncMock(
        spec=execution._settle_admission_refusal,
        side_effect=execution._settle_admission_refusal if route == "refusal-error" else None,
    )
    if route == "refusal-error":
        monkeypatch.setattr(
            service_module,
            "open_landscape_db",
            Mock(spec=service_module.open_landscape_db, side_effect=RuntimeError("audit record unreadable")),
        )
    monkeypatch.setattr(execution, "_settle_admission_refusal", admission_refusal)
    original_acquire = SessionOperationLease.acquire
    acquired = []

    async def observe_acquire(cls, authority: SessionOperationAuthority, **kwargs):
        lease = await original_acquire(authority, **kwargs)
        execution_fixture.track_route_lease(lease)
        acquired.append(lease)
        return lease

    monkeypatch.setattr(SessionOperationLease, "acquire", classmethod(observe_acquire))
    observation = (
        RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=False)
        if route == "mid-read"
        else RecoveryObservation(None, False, None)
    )
    if route in {"admitted-ended-meanwhile", "archived-ended-meanwhile"}:
        # The pass's own observation, then the refusal decision's later one.
        observations = iter([observation, RecoveryObservation(RunStatus.COMPLETED, False, None)])
        monkeypatch.setattr(
            recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, side_effect=lambda *a, **k: next(observations))
        )
    else:
        monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url="sqlite://", create_tables=False
    )
    settle = AsyncMock(spec=coordinator._settle_recovery)
    monkeypatch.setattr(coordinator, "_settle_recovery", settle)
    try:
        with capture_logs() as logs:
            await coordinator.recover()
        failed = [("run_recovery_candidate_failed", str(run.id), "RuntimeError")]
        assert [event for event in _recovery_events(logs) if event[0].endswith("failed")] == (
            failed if route in {"restore-error", "refusal-error"} else []
        )

        assert len(acquired) == 1
        lease = acquired[0]
        assert lease.closed
        assert executor.submit_calls == []
        # ``recover_run`` only assesses admission; the permit is issued by the
        # dispatched worker. A drift settlement after an allowed assessment
        # therefore has no permit or charge of recovery's to release.
        execution_sessions.issue_run_start_permit.assert_not_awaited()
        if route in {"admission-refused", "refusal-error"}:
            assert order == ["admission"]
            admission_refusal.assert_awaited_once_with(run.id, lease)
        else:
            admission_refusal.assert_not_awaited()
        writes = execution_sessions.session_operation_authority.mutate.call_args_list
        if route == "admitted-no-settlement":
            # No Landscape record, so the refusal decision declines and the
            # refusal is recorded as recovery-required under the caller's lease,
            # by the write that yields to a user cancel.
            assert len(writes) == 1
            context, write = writes[0].args
            assert context == lease.context
            tx = Mock(spec=SessionOperationMutationTransaction)
            tx.runs = Mock(spec=SessionOperationRunMutations)
            write(tx)
            tx.runs.mark_recovery_required_unless_cancelled.assert_called_once_with(
                run_id=run.id, reason=RecoveryRequiredReason.INCOMPLETE_SOURCE
            )
            tx.runs.mark_recovery_required.assert_not_called()
        else:
            assert writes == []
        if route in {"admitted-drift", "governance-on-drift"}:
            settle.assert_awaited_once()
            decision = settle.await_args.args[3]
            assert decision.reason is RecoveryRequiredReason.IMPLEMENTATION_DRIFT
            assert decision.message == "Not started. ELSPETH was updated before this run began, and nothing was processed. Start it again."
        elif route == "mid-read":
            settle.assert_awaited_once()
            assert settle.await_args.args[3] is MID_READ
        else:
            settle.assert_not_awaited()
        expected_order = {
            "admission-refused": ["admission"],
            "refusal-error": ["admission"],
            "admitted-drift": ["admission", "restore"],
            "admitted-no-settlement": ["admission", "restore"],
            "restore-error": ["admission", "restore"],
            "governance-on-drift": ["restore"],
            "mid-read": [],
            "admitted-ended-meanwhile": ["admission", "restore"],
            "archived-ended-meanwhile": [],
        }
        assert order == expected_order[route]
    finally:
        engine.dispose()


# --- A recovery pass visits every candidate; a failure at one of them is that run's alone ---


class _Candidates:
    """Discovery double: the recoverable runs a pass sees, in order."""

    session_operation_authority = None
    session_operation_owner_instance_id = "web-test"

    def __init__(self, runs):
        self._runs = tuple(runs)

    async def list_recoverable_run_records(self):
        return self._runs

    async def read_recoverable_run_record(self, run_id):
        raise AssertionError(f"every run is a candidate here, {run_id} too")


class _LiveRuns:
    def __init__(self, live_ids=()):
        self._live = frozenset(live_ids)
        self.left_open = frozenset()

    def get_left_open_runs(self):
        return self.left_open

    def forget_left_open_runs(self, run_ids):
        self.left_open -= run_ids

    def get_live_run_ids(self):
        return self._live

    def publish_run_holds(self, holds, kept, start_owner):
        self.holds = holds

    async def release_ended_run_leases(self, authority, *, owner_instance_id):
        return 0


def _loop_coordinator(monkeypatch, runs, failures, *, live_ids=()):
    """A coordinator whose per-candidate step records each visit and raises the scripted failure."""
    from types import SimpleNamespace

    from elspeth.web.execution.recovery import RunRecoveryCoordinator

    candidates = [SimpleNamespace(id=run_id) for run_id in runs]
    coordinator = RunRecoveryCoordinator(_Candidates(candidates), _LiveRuns(live_ids), None, landscape_url="sqlite://", create_tables=False)
    visited = []

    async def recover_candidate(candidate, *, early):
        visited.append(candidate.id)
        if candidate.id in failures:
            raise failures[candidate.id]

    monkeypatch.setattr(coordinator, "_recover_candidate", recover_candidate)
    return coordinator, visited


@pytest.mark.asyncio
@pytest.mark.parametrize("early", [False, True])
async def test_a_pass_first_releases_this_servers_ended_run_leases_and_then_lists_its_candidates(early):
    """The first step of every pass, with the session store's own authority and this server's id."""
    from elspeth.web.execution.recovery import RunRecoveryCoordinator

    steps = []

    class Sessions(_Candidates):
        session_operation_authority = object()
        session_operation_owner_instance_id = "web-this-server"

        async def list_recoverable_run_records(self):
            steps.append("candidates listed")
            return await super().list_recoverable_run_records()

    class Execution(_LiveRuns):
        async def release_ended_run_leases(self, authority, *, owner_instance_id):
            steps.append(("ended run leases released", authority is Sessions.session_operation_authority, owner_instance_id))
            return 0

    coordinator = RunRecoveryCoordinator(Sessions(()), Execution(), None, landscape_url="sqlite://", create_tables=False)
    await coordinator.recover(early=early)

    assert steps == [("ended run leases released", True, "web-this-server"), "candidates listed"]


@pytest.mark.asyncio
async def test_a_first_step_that_the_store_does_not_answer_ends_the_pass_with_that_error():
    """As a pass ends whose list of candidates gets no answer: nothing more is done in it, and the next pass tries again."""
    from sqlalchemy.exc import OperationalError

    from elspeth.web.execution.recovery import RunRecoveryCoordinator, is_retryable_recovery_failure

    steps = []

    class Sessions(_Candidates):
        async def list_recoverable_run_records(self):
            steps.append("candidates listed")
            return await super().list_recoverable_run_records()

    class Execution(_LiveRuns):
        answers = False

        async def release_ended_run_leases(self, authority, *, owner_instance_id):
            if not self.answers:
                raise _operational_error()
            return 0

    execution = Execution()
    coordinator = RunRecoveryCoordinator(Sessions(()), execution, None, landscape_url="sqlite://", create_tables=False)
    with pytest.raises(OperationalError) as raised:
        await coordinator.recover()
    assert is_retryable_recovery_failure(raised.value, sqlite_engine()) and steps == []

    execution.answers = True
    await coordinator.recover()
    assert steps == ["candidates listed"]


def _operational_error():
    return busy_store()


def _refused_admission():
    from elspeth.web.async_workers import WORKER_ADMISSION_REFUSED

    return WORKER_ADMISSION_REFUSED("shared pool admission refused")


def _stale_file():
    return OSError(errno.ESTALE, "stale file handle")


def _payload_binding(cause, kind=PayloadBindingError):
    error = kind("the payload root's binding")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("make_failure", "no_answer"),
    [
        pytest.param(_stale_file, True, id="stale"),
        pytest.param(lambda: TimeoutError(errno.ETIMEDOUT, "timed out"), True, id="timed-out"),
        pytest.param(lambda: PermissionError(errno.EACCES, "refused"), True, id="permission"),
        pytest.param(lambda: _payload_binding(_stale_file()), True, id="payload-root-record-unread"),
        pytest.param(lambda: _payload_binding(FileNotFoundError(2, "no record")), True, id="payload-root-record-absent"),
        pytest.param(lambda: _payload_binding(None), False, id="payload-root-differs"),
        pytest.param(lambda: _payload_binding(_stale_file(), PayloadProvisioningError), True, id="payload-root-not-opened"),
        pytest.param(lambda: _payload_binding(None, PayloadProvisioningError), False, id="payload-root-not-private"),
        pytest.param(lambda: _payload_binding(_stale_file(), PayloadUnavailableError), True, id="payload-file-unread"),
        pytest.param(lambda: ExceptionGroup("files", [_stale_file(), _stale_file()]), True, id="group"),
        pytest.param(lambda: ExceptionGroup("mixed", [_stale_file(), _operational_error()]), False, id="group-with-the-database"),
        pytest.param(lambda: FileNotFoundError(2, "no such file"), False, id="no-such-file"),
        pytest.param(_refused_admission, False, id="refused-admission"),
        pytest.param(_operational_error, False, id="database"),
    ],
)
def test_only_an_error_of_the_file_store_itself_is_no_answer_of_it(make_failure, no_answer):
    from elspeth.web.execution.recovery import file_store_did_not_answer

    assert file_store_did_not_answer(make_failure()) is no_answer


def _lost(reason=FenceLossReason.LEASE_EXPIRED):
    return SessionOperationFenceLost(reason)


@pytest.mark.parametrize(
    ("make_failure", "cause"),
    [
        pytest.param(_lost, "session_lease_lost", id="expired"),
        pytest.param(lambda: _lost(FenceLossReason.STALE_EPOCH), "session_lease_lost", id="taken-by-another"),
        pytest.param(lambda: _lost(FenceLossReason.RELEASED), "session_lease_lost", id="released"),
        pytest.param(lambda: _lost(FenceLossReason.OWNER_INACTIVE), "session_lease_lost", id="owner-inactive"),
        pytest.param(lambda: _lost(FenceLossReason.MISSING), None, id="fence-missing"),
        pytest.param(lambda: _lost(FenceLossReason.TOKEN_MISMATCH), None, id="fence-not-ours"),
        pytest.param(_stale_file, "file_store_unanswered", id="file-store"),
        pytest.param(lambda: RunRecoveryDeferred(RecoveryDeferralCause.AUDIT_STORE_UNANSWERED), "audit_store_unanswered", id="audit-store"),
        pytest.param(lambda: ExceptionGroup("visit and close", [_lost(), _lost()]), "session_lease_lost", id="group-of-lost"),
        pytest.param(
            lambda: ExceptionGroup("visit and close", [_stale_file(), ExceptionGroup("close", [_lost()])]),
            "session_lease_lost",
            id="lost-after-the-file-store",
        ),
        pytest.param(lambda: ExceptionGroup("files", [_stale_file(), _stale_file()]), "file_store_unanswered", id="group-of-files"),
        pytest.param(lambda: ExceptionGroup("mixed", [_lost(), RuntimeError("x")]), None, id="lost-with-a-failure"),
        pytest.param(lambda: ExceptionGroup("mixed", [_lost(), _operational_error()]), None, id="lost-with-the-database"),
        pytest.param(_operational_error, None, id="database"),
        pytest.param(lambda: AuditIntegrityError("corrupt"), None, id="audit-integrity"),
    ],
)
def test_what_puts_one_run_off_and_what_fails_the_pass(make_failure, cause):
    from elspeth.web.execution.recovery import recovery_deferral_cause

    assert recovery_deferral_cause(make_failure()) == cause


@pytest.mark.parametrize(
    ("make_failure", "retryable"),
    [
        pytest.param(_operational_error, True, id="operational"),
        pytest.param(_refused_admission, True, id="refused-admission"),
        pytest.param(lambda: ExceptionGroup("refusals", [_refused_admission(), _refused_admission()]), True, id="group-of-refusals"),
        pytest.param(lambda: ExceptionGroup("mixed", [_refused_admission(), RuntimeError("x")]), False, id="group-with-other"),
        pytest.param(lambda: ExceptionGroup("operational", [_operational_error()]), True, id="group-of-operational"),
        pytest.param(
            lambda: ExceptionGroup("outer", [ExceptionGroup("inner", [_refused_admission()]), _refused_admission()]),
            True,
            id="nested-group-of-refusals",
        ),
        pytest.param(
            lambda: ExceptionGroup("outer", [ExceptionGroup("inner", [_refused_admission(), RuntimeError("x")])]),
            False,
            id="nested-mixed-group",
        ),
        pytest.param(lambda: BaseExceptionGroup("g", [busy_store(), _refused_admission()]), True, id="group-of-no-answers"),
        pytest.param(lambda: BaseExceptionGroup("g", [busy_store(), asyncio.CancelledError()]), False, id="group-with-a-cancel"),
        pytest.param(lambda: refused(sqlite3.SQLITE_IOERR, "disk I/O error"), True, id="storage-away-read"),
        pytest.param(lambda: refused(sqlite3.SQLITE_CANTOPEN, "unable to open database file"), True, id="storage-away-open"),
        pytest.param(lambda: refused(sqlite3.SQLITE_FULL, "database or disk is full"), False, id="full"),
        pytest.param(lambda: refused(sqlite3.SQLITE_ERROR, "no such table: runs"), False, id="no-such-table"),
        pytest.param(undecodable_text, False, id="text-that-is-not-utf-8"),
        pytest.param(_stale_file, False, id="file-store"),
        pytest.param(lambda: AuditIntegrityError("corrupt"), False, id="audit-integrity"),
        pytest.param(lambda: RuntimeError("restore failed"), False, id="runtime"),
    ],
)
def test_retryable_recovery_failure_is_the_periodic_sweepers_classification(make_failure, retryable):
    from elspeth.web.execution.recovery import is_retryable_recovery_failure

    assert is_retryable_recovery_failure(make_failure(), sqlite_engine()) is retryable


class _UnknownFailure(Exception):
    """A failure that nothing in the product knows."""


def _recovery_events(logs):
    return [(entry["event"], entry["run_id"], entry["error_type"]) for entry in logs if entry["event"].startswith("run_recovery")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_failure",
    [
        pytest.param(lambda: _UnknownFailure("new"), id="unknown"),
        pytest.param(lambda: AuditIntegrityError("corrupt"), id="audit-integrity"),
        pytest.param(_operational_error, id="operational"),
        pytest.param(_refused_admission, id="refused-admission"),
        pytest.param(lambda: ExceptionGroup("close", [RuntimeError("x"), _UnknownFailure("new")]), id="group"),
    ],
)
async def test_a_failure_at_one_run_is_logged_once_and_never_leaves_the_pass(monkeypatch, make_failure):
    failure = make_failure()
    failures = {"run-a": failure}
    coordinator, visited = _loop_coordinator(monkeypatch, ["run-a", "run-b"], failures)

    with capture_logs() as logs:
        for _pass in range(7):
            await coordinator.recover()
        failures["run-a"] = KeyError("another cause")
        await coordinator.recover()
        await coordinator.recover()
        failures.clear()
        await coordinator.recover()
        await coordinator.recover()

    assert visited == ["run-a", "run-b"] * 11
    assert _recovery_events(logs) == [
        ("run_recovery_candidate_failed", "run-a", type(failure).__name__),
        ("run_recovery_candidate_failed", "run-a", "KeyError"),
        ("run_recovery_candidate_no_longer_fails", "run-a", "KeyError"),
    ]


@pytest.mark.asyncio
async def test_a_failed_run_whose_session_is_held_keeps_its_logged_failure(monkeypatch):
    """It is no candidate then, and the pass reads it by its id: still open, not readable, and at last ended."""
    from types import SimpleNamespace

    run_id = str(uuid4())
    coordinator, _visited = _loop_coordinator(monkeypatch, [run_id], {run_id: _UnknownFailure("new")})
    reads = iter([SimpleNamespace(status="running"), _UnknownFailure("no read"), None])

    async def read_recoverable_run_record(_run_id):
        read = next(reads)
        if isinstance(read, Exception):
            raise read
        return read

    coordinator._execution.left_open = frozenset({run_id})
    with capture_logs() as logs:
        await coordinator.recover()
        coordinator._sessions._runs = ()
        monkeypatch.setattr(coordinator._sessions, "read_recoverable_run_record", read_recoverable_run_record)
        await coordinator.recover()
        await coordinator.recover()
        assert _recovery_events(logs) == [("run_recovery_candidate_failed", run_id, "_UnknownFailure")]
        assert coordinator._execution.left_open == {run_id}
        await coordinator.recover()
    assert _recovery_events(logs)[1:] == [("run_recovery_candidate_no_longer_fails", run_id, "_UnknownFailure")]
    assert coordinator._execution.left_open == set()


@pytest.mark.asyncio
async def test_a_run_that_is_only_left_open_is_kept_while_its_session_is_held(monkeypatch):
    """The next attempt of its worker holds the session, so the run is no candidate and no visit of it has failed."""
    from types import SimpleNamespace

    run_id = str(uuid4())
    coordinator, _visited = _loop_coordinator(monkeypatch, [], {})
    coordinator._execution.left_open = frozenset({run_id})
    reads = iter([SimpleNamespace(status="running"), SimpleNamespace(status="completed")])

    async def read_recoverable_run_record(_run_id):
        return next(reads)

    monkeypatch.setattr(coordinator._sessions, "read_recoverable_run_record", read_recoverable_run_record)
    await coordinator.recover()
    assert coordinator._execution.left_open == {run_id}
    await coordinator.recover()
    assert coordinator._execution.left_open == set()


@pytest.mark.asyncio
async def test_a_run_whose_worker_leaves_it_open_during_the_list_is_not_forgotten_by_that_pass(monkeypatch):
    coordinator, _visited = _loop_coordinator(monkeypatch, [], {})

    async def list_recoverable_run_records():
        coordinator._execution.left_open = frozenset({"run-a"})
        return ()

    monkeypatch.setattr(coordinator._sessions, "list_recoverable_run_records", list_recoverable_run_records)
    await coordinator.recover()
    assert coordinator._execution.left_open == {"run-a"}


@pytest.mark.asyncio
async def test_a_failure_at_one_run_during_the_stop_of_the_server_is_logged_and_the_pass_ends_as_cancelled(monkeypatch):
    """The lease that closes after the failure hands both on as one group."""
    both = BaseExceptionGroup("closed", [asyncio.CancelledError(), _UnknownFailure("visit")])
    coordinator, visited = _loop_coordinator(monkeypatch, ["run-a", "run-b"], {"run-a": both})
    with capture_logs() as logs, pytest.raises(asyncio.CancelledError):
        await coordinator.recover()
    assert visited == ["run-a"]
    assert _recovery_events(logs) == [("run_recovery_candidate_failed", "run-a", "_UnknownFailure")]


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [[asyncio.CancelledError()], [asyncio.CancelledError(), KeyboardInterrupt()], [KeyboardInterrupt()]])
async def test_a_group_that_is_more_than_a_failed_visit_leaves_the_pass_as_it_is(monkeypatch, ended):
    group = BaseExceptionGroup("closed", ended)
    coordinator, _visited = _loop_coordinator(monkeypatch, ["run-a"], {"run-a": group})
    with capture_logs() as logs, pytest.raises(BaseExceptionGroup) as caught:
        await coordinator.recover()
    assert caught.value is group
    assert logs == []


def test_the_logged_failure_of_a_run_that_recovery_is_done_with_is_forgotten():
    from unittest.mock import Mock

    from elspeth.web.execution.service import ExecutionServiceImpl

    execution = Mock(spec=ExecutionServiceImpl)
    execution._left_open = {"run-a": (("RuntimeError",), True), "run-b": (("RuntimeError",), False)}
    assert ExecutionServiceImpl.get_left_open_runs(execution) == {"run-a", "run-b"}
    ExecutionServiceImpl.forget_left_open_runs(execution, frozenset({"run-a", "run-c"}))
    assert execution._left_open == {"run-b": (("RuntimeError",), False)}


@pytest.mark.asyncio
async def test_a_pass_that_cannot_list_the_runs_fails_as_a_whole(monkeypatch):
    coordinator, visited = _loop_coordinator(monkeypatch, ["run-a"], {})
    failure = _operational_error()

    async def list_recoverable_run_records():
        raise failure

    monkeypatch.setattr(coordinator._sessions, "list_recoverable_run_records", list_recoverable_run_records)
    with pytest.raises(type(failure)) as caught:
        await coordinator.recover()
    assert caught.value is failure
    assert visited == []


@pytest.mark.asyncio
async def test_recovery_pass_without_failures_visits_every_non_live_candidate(monkeypatch):
    coordinator, visited = _loop_coordinator(monkeypatch, ["run-a", "run-b", "run-c"], {}, live_ids={"run-b"})

    await coordinator.recover()

    assert visited == ["run-a", "run-c"]


@pytest.mark.asyncio
async def test_recovery_pass_cancellation_is_not_deferred(monkeypatch):

    earlier = RuntimeError("restore failed")
    coordinator, visited = _loop_coordinator(
        monkeypatch, ["run-a", "run-b", "run-c"], {"run-a": earlier, "run-b": asyncio.CancelledError()}
    )

    with capture_logs() as logs, pytest.raises(asyncio.CancelledError):
        await coordinator.recover()

    assert visited == ["run-a", "run-b"]
    # A failure seen before the cancellation is logged as it happened.
    assert _recovery_events(logs) == [("run_recovery_candidate_failed", "run-a", "RuntimeError")]


@pytest.mark.asyncio
async def test_integrity_failure_on_one_run_still_visits_the_next_run_and_changes_its_state(
    tmp_path, monkeypatch, execution_fixture: ExecutionTestCustody
):
    """Real path: the first run's fence is missing at acquire; the second run is still visited.

    The second run has no baseline, so its visit moves it to RECOVERY_REQUIRED
    (MISSING_BASELINE): proof the pass reached it, not that it was resumed.
    """
    from unittest.mock import AsyncMock

    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.web.blobs.service import BlobServiceImpl
    from elspeth.web.coordination.contracts import RecoveryRequiredReason, RunSagaState
    from elspeth.web.execution.recovery import RunRecoveryCoordinator
    from elspeth.web.sessions.models import session_operation_fences_table
    from tests.unit.web.execution.test_session_operation_lease import _execution_service

    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))

    async def seed_run():
        session_id = _insert_session(engine)
        compose = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.COMPOSE)
        run_id = UUID(
            await _seed_active_run(
                engine,
                session_id,
                session_operation_context=compose,
                status="pending",
                source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
            )
        )
        execute = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.EXECUTE)
        await sessions.update_run_status(run_id, "running", session_operation_context=execute)
        sessions.session_operation_authority.release(execute)
        return await sessions.get_run(run_id)

    corrupt_run = await seed_run()
    healthy_run = await seed_run()
    discover = sessions.list_recoverable_run_records

    async def discover_corrupt_first():
        candidates = {run.id: run for run in await discover()}
        assert set(candidates) == {corrupt_run.id, healthy_run.id}
        with engine.begin() as connection:
            connection.execute(
                delete(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(corrupt_run.session_id))
            )
        return (candidates[corrupt_run.id], candidates[healthy_run.id])

    monkeypatch.setattr(sessions, "list_recoverable_run_records", discover_corrupt_first)
    landscape_url = f"sqlite:///{tmp_path / 'landscape.db'}"
    with LandscapeDB.from_url(landscape_url):
        pass
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    recover_run = AsyncMock(spec=execution.recover_run, return_value=False)
    monkeypatch.setattr(execution, "recover_run", recover_run)
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url=landscape_url, create_tables=False
    )
    try:
        with capture_logs() as logs:
            await coordinator.recover()
        assert _recovery_events(logs) == [("run_recovery_candidate_failed", str(corrupt_run.id), "SessionOperationFenceLost")]
        healthy = await sessions.get_run(healthy_run.id)
        assert healthy.saga_state is RunSagaState.RECOVERY_REQUIRED
        assert healthy.recovery_required_reason is RecoveryRequiredReason.MISSING_BASELINE
    finally:
        engine.dispose()
