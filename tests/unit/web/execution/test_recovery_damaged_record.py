"""Which failures belong to one run's stored record, and how a pass reports them."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, OrchestrationInvariantError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import run_coordination_events_table
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.contracts import CancellationSource, RunSagaState
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution import recovery as recovery_module
from elspeth.web.execution.recovery import (
    RecoveryObservation,
    RunRecoveryCoordinator,
    _record_of,
    _require_records_agree,
    interruption_entry_point,
    observe_run,
)
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.protocol import DamagedRunRecordError, RunRecord, SessionOperationAuthority
from elspeth.web.sessions.service import SessionServiceImpl


def _database_failure() -> OperationalError:
    return OperationalError("SELECT 1", {}, Exception("the store did not answer"))


@pytest.mark.parametrize(
    "failure",
    [
        AuditIntegrityError("completed run without an end time"),
        ValueError("'finished-ish' is not a valid RunStatus"),
        LandscapeRecordError("multiple rows for one run"),
    ],
)
def test_damage_met_in_a_runs_own_rows_names_the_run(failure: Exception) -> None:
    with pytest.raises(DamagedRunRecordError) as caught, _record_of("run-1"):
        raise failure
    assert (caught.value.run_id, caught.value.error_type) == ("run-1", type(failure).__name__)
    assert caught.value.__cause__ is failure
    assert str(failure) not in str(caught.value)


@pytest.mark.parametrize("failure", [FrameworkBugError("bug"), OrchestrationInvariantError("bug"), TypeError("bug"), _database_failure()])
def test_program_errors_and_database_errors_pass_through(failure: Exception) -> None:
    with pytest.raises(type(failure)) as caught, _record_of("run-1"):
        raise failure
    assert caught.value is failure


def test_a_store_that_does_not_answer_the_recorder_passes_through() -> None:
    with pytest.raises(LandscapeRecordError) as caught, _record_of("run-1"):
        raise LandscapeRecordError("database query failed") from _database_failure()
    assert not isinstance(caught.value, DamagedRunRecordError)


def _landscape_with_run(tmp_path: Path, run_id: str) -> str:
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    with LandscapeDB.from_url(url, create_tables=True) as db:
        RecorderFactory(db).run_lifecycle.begin_run(
            config={},
            canonical_version="v1",
            run_id=run_id,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
    return url


@pytest.mark.parametrize("context", ["not json", "[]", '{"other": 1}', '{"entry_point": 5}'])
def test_every_damaged_leadership_event_names_the_run(tmp_path: Path, context: str) -> None:
    url = _landscape_with_run(tmp_path, "run-1")
    with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.begin() as connection:
        connection.execute(update(run_coordination_events_table).values(context_json=context))
    with pytest.raises(DamagedRunRecordError) as caught:
        interruption_entry_point(url, "run-1", create_tables=False)
    assert (caught.value.run_id, caught.value.error_type) == ("run-1", "AuditIntegrityError")


def test_a_running_run_and_an_absent_one_are_not_damaged(tmp_path: Path) -> None:
    url = _landscape_with_run(tmp_path, "run-1")
    running, absent = (observe_run(url, run_id, create_tables=False) for run_id in ("run-1", "run-2"))
    assert (running.status, running.live_leader, running.accounting) == (RunStatus.RUNNING, True, None)
    assert absent == RecoveryObservation(None, False, None)


@pytest.mark.parametrize(
    ("landscape_status", "agree"),
    [(RunStatus.FAILED, True), (RunStatus.INTERRUPTED, True), (RunStatus.RUNNING, True), (None, True), (RunStatus.COMPLETED, False)],
)
def test_a_refused_admission_contradicts_a_successful_landscape_run(landscape_status: RunStatus | None, agree: bool) -> None:
    refused = Mock(spec=RunRecord, status="failed", saga_state=RunSagaState.ADMISSION_REFUSAL_PENDING)
    with nullcontext() if agree else pytest.raises(AuditIntegrityError, match="Admission refusal conflicts"):
        _require_records_agree(refused, RecoveryObservation(landscape_status, False, None))


@pytest.mark.asyncio
async def test_a_damaged_leadership_record_stops_the_closing_steps_before_their_first_write(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(spec=RunRecord, id=uuid4(), status="cancelled", cancellation_source=CancellationSource.RECONCILER)
    sessions = Mock(spec=SessionServiceImpl)
    sessions.session_operation_authority = Mock(spec=SessionOperationAuthority)
    coordinator = RunRecoveryCoordinator(
        sessions, Mock(spec=ExecutionServiceImpl), Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False
    )
    damage = DamagedRunRecordError(str(run.id), error_type="AuditIntegrityError")
    monkeypatch.setattr(coordinator, "_interrupter_of", Mock(spec=coordinator._interrupter_of, side_effect=damage))
    with pytest.raises(DamagedRunRecordError) as caught:
        await coordinator._close_projected_run(
            run, RecoveryObservation(RunStatus.INTERRUPTED, False, None), Mock(spec=SessionOperationLease)
        )
    assert caught.value is damage
    sessions.session_operation_authority.mutate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ValueError("bug in a recovery step"), AuditIntegrityError("a broken guard of the program")])
async def test_the_same_classes_raised_outside_the_step_still_end_the_pass(failure: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(spec=RunRecord, id=uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    execution = Mock(spec=ExecutionServiceImpl)
    execution.get_live_run_ids.return_value = frozenset()
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    monkeypatch.setattr(coordinator, "_recover_candidate", AsyncMock(spec=coordinator._recover_candidate, side_effect=failure))
    with pytest.raises(type(failure)) as caught:
        await coordinator.recover()
    assert caught.value is failure
    execution.set_damaged_runs.assert_not_called()


@pytest.mark.asyncio
async def test_a_damaged_run_is_counted_and_logged_once_and_the_pass_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    damaged, healthy = (Mock(spec=RunRecord, id=uuid4()) for _ in range(2))
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(damaged, healthy))
    execution = Mock(spec=ExecutionServiceImpl)
    execution.get_live_run_ids.return_value = frozenset()
    counted: list[tuple[int, dict[str, Any]]] = []
    counter = Mock(spec=["add"])
    counter.add.side_effect = lambda amount, attributes: counted.append((amount, attributes))
    monkeypatch.setattr(recovery_module, "_DAMAGED_RUN_RECORDS_COUNTER", counter)
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    visited: list[Any] = []

    async def visit(run: RunRecord) -> None:
        visited.append(run.id)
        if run is damaged:
            coordinator._set_aside(DamagedRunRecordError(str(run.id), error_type="ValueError"))

    monkeypatch.setattr(coordinator, "_recover_candidate", visit)

    with capture_logs() as logs:
        await coordinator.recover()
        await coordinator.recover()

    assert visited == [damaged.id, healthy.id] * 2
    assert counted == [(1, {"error_type": "ValueError"})]
    (report,) = logs
    assert (report["event"], report["log_level"], report["run_id"], report["error_type"]) == (
        "run_recovery_record_damaged",
        "error",
        str(damaged.id),
        "ValueError",
    )
    execution.set_damaged_runs.assert_called_once_with({str(damaged.id): "ValueError"})

    # No longer a candidate: this process lets go of it.
    sessions.list_recoverable_run_records.return_value = (healthy,)
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=None)
    await coordinator.recover()
    execution.set_damaged_runs.assert_called_with({})


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [_database_failure(), ValueError("bug in the read")])
async def test_a_failed_second_look_keeps_the_run_listed_and_is_a_failure_of_the_pass(failure: Exception) -> None:
    run_id = str(uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(
        spec=SessionServiceImpl.list_recoverable_run_records,
        side_effect=[(DamagedRunRecordError(run_id, error_type="ValueError"),), ()],
    )
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, side_effect=failure)
    execution = Mock(spec=ExecutionServiceImpl)
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    await coordinator.recover()
    with pytest.raises(type(failure)) as caught:
        await coordinator.recover()
    assert caught.value is failure
    execution.set_damaged_runs.assert_called_once_with({run_id: "ValueError"})


@pytest.mark.asyncio
@pytest.mark.parametrize("live_leader", [False, True], ids=["nobody at work", "a live leader"])
async def test_a_second_look_leaves_a_contradiction_to_a_live_leader(monkeypatch: pytest.MonkeyPatch, live_leader: bool) -> None:
    """The second look decides as a visit would: with a live leader the records are still being written."""
    run = Mock(spec=RunRecord, id=uuid4(), status="completed", saga_state=RunSagaState.RUNNING)
    sessions = Mock(spec=SessionServiceImpl)
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=run)
    observation = RecoveryObservation(RunStatus.FAILED, live_leader, None)
    monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    coordinator = RunRecoveryCoordinator(
        sessions, Mock(spec=ExecutionServiceImpl), Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False
    )
    assert await coordinator._still_damaged(str(run.id)) is not live_leader


@pytest.mark.asyncio
async def test_a_listed_run_at_work_in_this_process_is_not_visited_and_leaves_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(spec=RunRecord, id=uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=run)
    execution = Mock(spec=ExecutionServiceImpl)
    execution.get_live_run_ids.side_effect = [frozenset(), {str(run.id)}]
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    visit = AsyncMock(
        spec=coordinator._recover_candidate,
        side_effect=lambda _run: coordinator._set_aside(DamagedRunRecordError(str(run.id), error_type="ValueError")),
    )
    monkeypatch.setattr(coordinator, "_recover_candidate", visit)
    observation = RecoveryObservation(RunStatus.RUNNING, True, None)
    monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    await coordinator.recover()
    execution.set_damaged_runs.assert_called_once_with({str(run.id): "ValueError"})
    await coordinator.recover()
    visit.assert_awaited_once()
    execution.set_damaged_runs.assert_called_with({})
