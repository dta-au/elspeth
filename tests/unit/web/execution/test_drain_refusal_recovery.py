"""A real worker-generation drain leaves a refused failure record for recovery."""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any, Never
from unittest.mock import patch
from uuid import UUID

import pytest
import structlog

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.web import async_workers
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import SessionDerivedCustodyError
from elspeth.web.execution import service as execution_service
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.execution.service import ExecutionServiceImpl, _exception_class_chain
from elspeth.web.required_executor import RequiredGenerationUnavailable
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import grant_test_pipeline_user
from tests.fixtures.landscape import leader_token_for, make_factory
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.secret_audit import scoped_secret_service_without_secrets
from tests.helpers.session_fences import seed_live_operation_context
from tests.unit.web.blobs.test_service import _seed_active_run
from tests.unit.web.blobs.test_service_fencing import _insert_session
from tests.unit.web.execution.test_preflight_side_effects import _minimal_csv_pipeline_yaml, _web_settings
from tests.unit.web.execution.test_session_operation_lease import _YamlGenerator

execution_fixture = execution_custody.execution_fixture


class _UnrelatedRecordFault(RuntimeError):
    pass


class _FaultingBlobService(BlobServiceImpl):
    def __init__(self, engine: Any, root: Path, fault: _UnrelatedRecordFault) -> None:
        super().__init__(engine, root)
        self.fault = fault

    async def finalize_run_output_blobs(self, run_id: UUID, success: bool, *, session_operation_context: SessionOperationContext) -> Never:
        raise self.fault


@pytest.mark.asyncio
async def test_interrupt_opening_landscape_leaves_pending_run_for_orphan_cleanup(
    tmp_path: Path, execution_fixture: ExecutionTestCustody
) -> None:
    """An interrupted audit open must leave a pending run that startup cleanup can finish."""
    loop = asyncio.get_running_loop()
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
        session_id = _insert_session(engine)
        with engine.begin() as connection:
            grant_test_pipeline_user(connection, identity_id="test-user")
        compose = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.COMPOSE)
        run_id = UUID(
            await _seed_active_run(
                engine,
                session_id,
                session_operation_context=compose,
                source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
            )
        )
        execution = execution_fixture.bind(
            ExecutionServiceImpl.for_trained_operator(
                loop=loop,
                broadcaster=ProgressBroadcaster(loop),
                settings=_web_settings(tmp_path),
                session_service=sessions,
                secret_service=scoped_secret_service_without_secrets(engine),
                blob_service=BlobServiceImpl(engine, tmp_path),
                yaml_generator=_YamlGenerator(),
                telemetry=build_sessions_telemetry(),
                execution_lease_release_registry=execution_fixture.registry(loop),
            )
        )
        execute = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.EXECUTE)
        async with SessionOperationLease(
            sessions.session_operation_authority, execute, lease_seconds=600, renew_interval_seconds=300
        ) as lease:
            signal = KeyboardInterrupt()
            with (
                patch.object(execution_service, "open_landscape_db", side_effect=signal),
                pytest.raises((KeyboardInterrupt, SessionDerivedCustodyError)) as caught,
            ):
                await asyncio.to_thread(
                    execution._run_pipeline,
                    str(run_id),
                    _minimal_csv_pipeline_yaml(tmp_path),
                    threading.Event(),
                    session_operation_lease=lease,
                )
            # Terminal settlement can refuse the still-pending row during unwinding.
            assert caught.value is signal or caught.value.__context__ is signal
            assert (await sessions.get_run(run_id)).status == "pending"

        assert await sessions.cancel_all_orphaned_runs(exclude_run_ids=execution.get_live_run_ids()) == 1
        assert (await sessions.get_run(run_id)).status == "cancelled"
        assert await sessions.get_active_run(session_id) is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_refused_failure_record_is_settled_by_recovery(tmp_path: Path, execution_fixture: ExecutionTestCustody) -> None:
    await _exercise_failure_during_drain(tmp_path, execution_fixture, release_before_guard=False)


@pytest.mark.asyncio
async def test_fence_loss_during_drain_stops_recording_until_recovery(tmp_path: Path, execution_fixture: ExecutionTestCustody) -> None:
    await _exercise_failure_during_drain(tmp_path, execution_fixture, release_before_guard=True)


async def _exercise_failure_during_drain(tmp_path: Path, execution_fixture: ExecutionTestCustody, *, release_before_guard: bool) -> None:
    loop = asyncio.get_running_loop()
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    settings = _web_settings(tmp_path)
    blob_service = BlobServiceImpl(engine, tmp_path)
    old_log_config = structlog.get_config()
    lease: SessionOperationLease | None = None
    hold_release: threading.Event | None = None
    try:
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
        lease = SessionOperationLease(sessions.session_operation_authority, execute, lease_seconds=600, renew_interval_seconds=300)

        (settings.data_dir / "runs").mkdir()
        landscape_url = settings.get_landscape_url()
        with LandscapeDB.from_url(landscape_url, create_tables=True) as landscape:
            factory = make_factory(landscape)
            factory.run_lifecycle.begin_run(
                {}, "v1", run_id=str(run_id), openrouter_catalog_sha256="0" * 64, openrouter_catalog_source="bundled"
            )
            owner = leader_token_for(landscape, str(run_id))
            factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
            factory.run_coordination.release_seat(token=owner)

        execution = execution_fixture.bind(
            ExecutionServiceImpl.for_trained_operator(
                loop=loop,
                broadcaster=ProgressBroadcaster(loop),
                settings=settings,
                session_service=sessions,
                secret_service=scoped_secret_service_without_secrets(engine),
                yaml_generator=_YamlGenerator(),
                telemetry=build_sessions_telemetry(),
                blob_service=blob_service,
                execution_lease_release_registry=execution_fixture.registry(loop),
            )
        )
        generation = async_workers._generation_for(async_workers._get_shared_executor())
        hold_entered = threading.Event()
        hold_release = threading.Event()

        def hold_generation() -> None:
            hold_entered.set()
            assert hold_release.wait(30)

        held_work = asyncio.create_task(async_workers.run_sync_in_worker(hold_generation))
        assert await asyncio.to_thread(hold_entered.wait, 5)
        root = OSError("original source cause")
        events: list[str] = []
        original: BaseException | None = None
        original_context: BaseException | None = None
        lost: list[SessionOperationFenceLost] = []
        guard = SessionOperationLease.guard_external_effect

        def observe_guard(owner: SessionOperationLease) -> None:
            try:
                guard(owner)
            except SessionOperationFenceLost as exc:
                lost.append(exc)
                raise

        def observe_and_drain(_logger: Any, _method: str, event: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
            nonlocal original, original_context
            name = str(event["event"])
            events.append(name)
            if name == "run_pipeline_failed" and original is None:
                original = sys.exception()
                assert original is not None
                assert event["exc_class"] == type(original).__name__
                assert event["traceback_frames"]
                original_context = original.__context__
                original.__cause__ = root
                original.__suppress_context__ = True
                quarantined = threading.Event()

                def begin_quarantine() -> None:
                    generation.quarantine()
                    quarantined.set()

                loop.call_soon_threadsafe(begin_quarantine)
                assert quarantined.wait(5)
                if release_before_guard:
                    sessions.session_operation_authority.release(execute)
            if name == "run_recording_deferred_during_drain":
                assert event["step"] == "failure_finalize"
                assert event["refusal_class"] == "RequiredGenerationUnavailable"
            return event

        structlog.configure(processors=[observe_and_drain, structlog.processors.JSONRenderer()])
        with (
            patch.object(SessionOperationLease, "guard_external_effect", observe_guard),
            patch.object(blob_service, "finalize_run_output_blobs", wraps=blob_service.finalize_run_output_blobs) as finalize,
            patch.object(sessions, "update_run_status", wraps=sessions.update_run_status) as update,
            patch.object(sessions, "append_run_event", wraps=sessions.append_run_event) as append,
            pytest.raises(Exception) as raised,
        ):
            await asyncio.to_thread(
                execution._run_pipeline,
                str(run_id),
                ": : malformed yaml",
                threading.Event(),
                session_operation_lease=lease,
            )
        assert original is not None and events.count("run_pipeline_failed") == 1
        assert original.__cause__ is root
        assert original.__context__ is original_context
        assert original.__suppress_context__ is True
        assert _exception_class_chain(original)[:2] == [type(original).__name__, "OSError"]
        update.assert_not_called()
        append.assert_not_called()
        if release_before_guard:
            assert len(lost) == 1 and raised.value is lost[0]
            assert lost[0].reason is FenceLossReason.RELEASED
            assert lost[0].__context__ is original
            assert "run_recording_deferred_during_drain" not in events
            finalize.assert_not_called()
        else:
            assert raised.value is original and not lost
            assert events.count("run_recording_deferred_during_drain") == 1
            assert events.index("run_pipeline_failed") < events.index("run_recording_deferred_during_drain")
            finalize.assert_awaited_once()
        hold_release.set()
        await held_work
        assert await asyncio.to_thread(generation.recovery_finished.wait, 60)
        assert (await sessions.get_run(run_id)).status == "running"

        assert await sessions.list_run_events(run_id) == []
        if release_before_guard:
            with pytest.raises(SessionOperationFenceLost) as close:
                await lease.close()
            assert close.value.reason is FenceLossReason.RELEASED
        else:
            await lease.close()
        lease = None
        coordinator = RunRecoveryCoordinator(sessions, execution, blob_service, landscape_url=landscape_url, create_tables=False)
        with patch.object(blob_service, "finalize_run_output_blobs", wraps=blob_service.finalize_run_output_blobs) as recovered:
            await coordinator.recover()
        recovered.assert_awaited_once()
        successor = recovered.await_args.kwargs["session_operation_context"]
        assert successor.operation_kind is SessionOperationKind.EXECUTE
        assert successor.fence.session_id == execute.fence.session_id
        assert successor.fence.operation_epoch > execute.fence.operation_epoch
        settled = await sessions.get_run(run_id)
        assert settled.status == "failed"
        assert settled.saga_state.value == "terminal"
        assert (RequiredGenerationUnavailable,) == execution_service._DRAIN_RECORDING_REFUSALS
    finally:
        structlog.configure(**old_log_config)
        if hold_release is not None:
            hold_release.set()
        if lease is not None and not lease.closed:
            await lease.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_unrelated_record_fault_is_not_contained(tmp_path: Path, execution_fixture: ExecutionTestCustody) -> None:
    loop = asyncio.get_running_loop()
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    fault = _UnrelatedRecordFault("recording collaborator failed")
    lease: SessionOperationLease | None = None
    try:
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
        lease = SessionOperationLease(sessions.session_operation_authority, execute, lease_seconds=600, renew_interval_seconds=300)
        execution = execution_fixture.bind(
            ExecutionServiceImpl.for_trained_operator(
                loop=loop,
                broadcaster=ProgressBroadcaster(loop),
                settings=_web_settings(tmp_path),
                session_service=sessions,
                secret_service=scoped_secret_service_without_secrets(engine),
                yaml_generator=_YamlGenerator(),
                telemetry=build_sessions_telemetry(),
                blob_service=_FaultingBlobService(engine, tmp_path, fault),
                execution_lease_release_registry=execution_fixture.registry(loop),
            )
        )
        with pytest.raises(_UnrelatedRecordFault) as raised:
            await asyncio.to_thread(
                execution._run_pipeline,
                str(run_id),
                ": : malformed yaml",
                threading.Event(),
                session_operation_lease=lease,
            )
        assert raised.value is fault
    finally:
        if lease is not None:
            await lease.close()
        engine.dispose()
