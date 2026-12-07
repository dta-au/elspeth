"""A refused terminal record remains available to the recovery coordinator."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.execution import service as execution_service
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.required_executor import RequiredGenerationUnavailable
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.landscape import leader_token_for, make_factory
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.session_fences import seed_live_operation_context
from tests.unit.web.blobs.test_service import _seed_active_run
from tests.unit.web.blobs.test_service_fencing import _insert_session
from tests.unit.web.execution.test_session_operation_lease import _execution_service

execution_fixture = execution_custody.execution_fixture


class _DrainRefusingSessions(SessionServiceImpl):
    refuse_recording = False

    async def _run_sync(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        if self.refuse_recording:
            raise RequiredGenerationUnavailable("shared worker pool is draining")
        return await super()._run_sync(func, *args, **kwargs)


@pytest.mark.asyncio
async def test_refused_failure_record_is_settled_by_recovery(tmp_path: Path, execution_fixture: ExecutionTestCustody) -> None:
    assert "_preserve_original_on_drain" in vars(execution_service), "failure recording must preserve the original drain outcome"
    guard = execution_service._preserve_original_on_drain

    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    sessions = _DrainRefusingSessions(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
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

        landscape_url = f"sqlite:///{tmp_path / 'landscape.db'}"
        with LandscapeDB.from_url(landscape_url, create_tables=True) as landscape:
            factory = make_factory(landscape)
            factory.run_lifecycle.begin_run(
                {}, "v1", run_id=str(run_id), openrouter_catalog_sha256="0" * 64, openrouter_catalog_source="bundled"
            )
            owner = leader_token_for(landscape, str(run_id))
            factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
            factory.run_coordination.release_seat(token=owner)

        original = RuntimeError("pipeline failed")
        sessions.refuse_recording = True
        with pytest.raises(RuntimeError) as raised, guard(original, run_id=str(run_id), step="failure_status"):
            await sessions.update_run_status(run_id, "failed", error="pipeline failed", session_operation_context=execute)
        assert raised.value is original
        sessions.refuse_recording = False
        assert (await sessions.get_run(run_id)).status == "running"
        sessions.session_operation_authority.release(execute)

        execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
        coordinator = RunRecoveryCoordinator(
            sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url=landscape_url, create_tables=False
        )
        await coordinator.recover()
        settled = await sessions.get_run(run_id)
        assert settled.status == "failed"
        assert settled.saga_state.value == "terminal"
    finally:
        engine.dispose()
