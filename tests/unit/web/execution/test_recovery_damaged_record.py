"""Which failures belong to one run's stored record, and how a pass reports them."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, OrchestrationInvariantError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import run_coordination_events_table
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.contracts import CancellationSource, FenceLossReason, RunSagaState, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution import recovery as recovery_module
from elspeth.web.execution.recovery import (
    RecoveryObservation,
    RunRecoveryCoordinator,
    _require_records_agree,
    interruption_entry_point,
    observe_run,
)
from elspeth.web.execution.settlement import CONTINUATIONS_USED_UP, RecoveryDeferralCause, RunRecoveryDeferred
from elspeth.web.landscape_access import record_of_run
from elspeth.web.sessions.protocol import (
    DamagedRunRecordError,
    RunRecord,
    SessionOperationAuthority,
    SessionOperationMutationTransaction,
    SessionOperationRunMutations,
)
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.recovery_doubles import execution_service_double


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
    with pytest.raises(DamagedRunRecordError) as caught, record_of_run("run-1"):
        raise failure
    assert (caught.value.run_id, caught.value.error_type) == ("run-1", type(failure).__name__)
    assert caught.value.__cause__ is failure
    assert str(failure) not in str(caught.value)


@pytest.mark.parametrize("failure", [FrameworkBugError("bug"), OrchestrationInvariantError("bug"), TypeError("bug"), _database_failure()])
def test_program_errors_and_database_errors_pass_through(failure: Exception) -> None:
    with pytest.raises(type(failure)) as caught, record_of_run("run-1"):
        raise failure
    assert caught.value is failure


def test_a_store_that_does_not_answer_the_recorder_passes_through() -> None:
    with pytest.raises(LandscapeRecordError) as caught, record_of_run("run-1"):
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
        sessions, execution_service_double(), Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False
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
async def test_the_same_classes_raised_outside_the_step_are_not_called_damage(failure: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(spec=RunRecord, id=uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    execution = execution_service_double()
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    monkeypatch.setattr(coordinator, "_recover_candidate", AsyncMock(spec=coordinator._recover_candidate, side_effect=failure))
    with capture_logs() as logs:
        await coordinator.recover()
    assert [(event["event"], event["run_id"], event["error_type"]) for event in logs] == [
        ("run_recovery_candidate_failed", str(run.id), type(failure).__name__)
    ]
    execution.set_damaged_runs.assert_not_called()


def _coordinator_with_permit_read(
    *, read: Exception | None = None, transaction: Exception | None = None
) -> tuple[RunRecoveryCoordinator, Mock]:
    """``read`` fails the look at the permit itself, ``transaction`` the fenced transaction around it."""
    runs = Mock(spec=SessionOperationRunMutations)
    runs.verify_start_permit_for_recovery.side_effect = read
    sessions = Mock(spec=SessionServiceImpl)
    sessions.session_operation_authority = Mock(spec=SessionOperationAuthority)

    def mutate(_context: Any, mutation: Any) -> Any:
        if transaction is not None:
            raise transaction
        return mutation(Mock(spec=SessionOperationMutationTransaction, runs=runs))

    sessions.session_operation_authority.mutate.side_effect = mutate
    coordinator = RunRecoveryCoordinator(
        sessions, execution_service_double(), Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False
    )
    return coordinator, runs


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [AuditIntegrityError("hash mismatch"), ValueError("not a decision")])
async def test_a_damaged_permit_names_the_run_before_it_is_claimed(failure: Exception) -> None:
    run = Mock(spec=RunRecord, id=uuid4())
    coordinator, runs = _coordinator_with_permit_read(read=failure)
    with pytest.raises(DamagedRunRecordError) as caught:
        await coordinator._rebind_for_recover_run(run, Mock(spec=SessionOperationLease))
    assert caught.value.run_id == str(run.id)
    runs.rebind_run_ownership.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [AuditIntegrityError("the fence is damaged"), ValueError("bug"), _database_failure()])
async def test_a_failure_of_the_transaction_around_the_permit_is_not_the_runs(failure: Exception) -> None:
    coordinator, runs = _coordinator_with_permit_read(transaction=failure)
    with pytest.raises(type(failure)) as caught:
        await coordinator._rebind_for_recover_run(Mock(spec=RunRecord, id=uuid4()), Mock(spec=SessionOperationLease))
    assert caught.value is failure
    runs.rebind_run_ownership.assert_not_called()


@pytest.mark.asyncio
async def test_a_lease_lost_before_the_permit_is_read_leaves_the_run_to_the_next_pass() -> None:
    coordinator, runs = _coordinator_with_permit_read(transaction=SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE))
    assert await coordinator._rebind_for_recover_run(Mock(spec=RunRecord, id=uuid4()), Mock(spec=SessionOperationLease)) is False
    runs.rebind_run_ownership.assert_not_called()


@pytest.mark.asyncio
async def test_a_damaged_run_is_counted_and_logged_once_and_the_pass_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    damaged, healthy = (Mock(spec=RunRecord, id=uuid4()) for _ in range(2))
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(damaged, healthy))
    execution = execution_service_double()
    counted: list[tuple[int, dict[str, Any]]] = []
    counter = Mock(spec=["add"])
    counter.add.side_effect = lambda amount, attributes: counted.append((amount, attributes))
    monkeypatch.setattr(recovery_module, "_DAMAGED_RUN_RECORDS_COUNTER", counter)
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    visited: list[Any] = []

    async def visit(run: RunRecord, *, early: bool) -> None:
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
async def test_a_failed_second_look_keeps_the_run_listed_and_is_logged_for_that_run(failure: Exception) -> None:
    run_id = str(uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(
        spec=SessionServiceImpl.list_recoverable_run_records,
        side_effect=[(DamagedRunRecordError(run_id, error_type="ValueError"),), ()],
    )
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, side_effect=failure)
    execution = execution_service_double()
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    with capture_logs() as logs:
        await coordinator.recover()
        await coordinator.recover()
    assert [(event["event"], event["run_id"], event["error_type"]) for event in logs] == [
        ("run_recovery_record_damaged", run_id, "ValueError"),
        ("run_recovery_candidate_failed", run_id, type(failure).__name__),
    ]
    execution.set_damaged_runs.assert_called_once_with({run_id: "ValueError"})


@pytest.mark.asyncio
async def test_a_listed_run_whose_visit_failed_is_not_looked_at_again_in_that_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(spec=RunRecord, id=uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    # A second look would find nothing left to recover and take the run off the list.
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=None)
    execution = execution_service_double()
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    failure = _database_failure()
    first_visit = [True]

    async def visit(_run: RunRecord, *, early: bool) -> None:
        if not first_visit:
            raise failure
        first_visit.clear()
        coordinator._set_aside(DamagedRunRecordError(str(run.id), error_type="ValueError"))

    monkeypatch.setattr(coordinator, "_recover_candidate", visit)
    await coordinator.recover()
    with capture_logs() as logs:
        await coordinator.recover()
    sessions.read_recoverable_run_record.assert_not_awaited()
    execution.set_damaged_runs.assert_called_once_with({str(run.id): "ValueError"})
    assert [event["run_id"] for event in logs if event["event"] == "run_recovery_candidate_failed"] == [str(run.id)]


def _second_look_at(run: Mock, observation: RecoveryObservation, monkeypatch: pytest.MonkeyPatch) -> tuple[RunRecoveryCoordinator, Mock]:
    sessions = Mock(spec=SessionServiceImpl)
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=run)
    monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    coordinator = RunRecoveryCoordinator(
        sessions, execution_service_double(), Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False
    )
    # The run's resume record lies in the audit store, which these cases do not have.
    monkeypatch.setattr(coordinator, "_require_resume_record", AsyncMock(spec=coordinator._require_resume_record))
    return coordinator, sessions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_status", "landscape_status", "live_leader", "still_damaged"),
    [
        ("running", RunStatus.RUNNING, True, False),
        ("running", RunStatus.RUNNING, False, True),
        # Both records have ended and contradict each other, whoever takes the lead (an export does).
        ("completed", RunStatus.FAILED, True, True),
        ("completed", RunStatus.FAILED, False, True),
    ],
)
async def test_a_live_leader_takes_only_a_run_at_work_off_the_list(
    monkeypatch: pytest.MonkeyPatch, session_status: str, landscape_status: RunStatus, live_leader: bool, still_damaged: bool
) -> None:
    run = Mock(spec=RunRecord, id=uuid4(), status=session_status, saga_state=RunSagaState.RUNNING)
    coordinator, sessions = _second_look_at(run, RecoveryObservation(landscape_status, live_leader, None), monkeypatch)
    sessions.verify_recoverable_start_permit = AsyncMock(
        spec=SessionServiceImpl.verify_recoverable_start_permit,
        side_effect=DamagedRunRecordError(str(run.id), error_type="AuditIntegrityError"),
    )
    assert await coordinator._still_damaged(str(run.id)) is still_damaged


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_status", "sources_complete", "cancelled", "read_by_a_visit"),
    [
        ("running", False, None, True),
        # Whether a run whose sources are complete goes on depends on it as well.
        ("running", True, None, True),
        ("running", False, "requested", False),
        ("cancelled", True, "by recovery", True),
        ("cancelled", True, "requested", False),
    ],
)
async def test_the_second_look_reads_the_interrupter_only_where_a_visit_does(
    monkeypatch: pytest.MonkeyPatch, session_status: str, sources_complete: bool, cancelled: str | None, read_by_a_visit: bool
) -> None:
    run = Mock(
        spec=RunRecord,
        id=uuid4(),
        status=session_status,
        saga_state=RunSagaState.CANCEL_PENDING if session_status == "cancelled" else RunSagaState.RUNNING,
        cancel_requested_at=datetime.now(UTC) if cancelled == "requested" else None,
        cancellation_source=CancellationSource.RECONCILER if cancelled == "by recovery" else None,
    )
    observation = RecoveryObservation(RunStatus.INTERRUPTED, False, None, sources_complete=sources_complete)
    coordinator, _sessions = _second_look_at(run, observation, monkeypatch)
    damage = DamagedRunRecordError(str(run.id), error_type="AuditIntegrityError")
    monkeypatch.setattr(recovery_module, "_read_interruption", Mock(spec=recovery_module._read_interruption, side_effect=damage))
    assert await coordinator._still_damaged(str(run.id)) is read_by_a_visit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("landscape_status", "interrupted_by", "handed_over"),
    [
        (RunStatus.RUNNING, None, True),
        (None, None, True),
        (RunStatus.INTERRUPTED, "run", True),
        (RunStatus.INTERRUPTED, "abandon", False),
        (RunStatus.FAILED, None, False),
    ],
)
async def test_the_second_look_reads_the_permit_of_every_run_that_a_visit_hands_over(
    monkeypatch: pytest.MonkeyPatch, landscape_status: RunStatus | None, interrupted_by: str | None, handed_over: bool
) -> None:
    run = Mock(spec=RunRecord, id=uuid4(), status="running", saga_state=RunSagaState.RUNNING, cancel_requested_at=None)
    observation = RecoveryObservation(landscape_status, False, None, sources_complete=True)
    coordinator, sessions = _second_look_at(run, observation, monkeypatch)
    sessions.verify_recoverable_start_permit = AsyncMock(
        spec=SessionServiceImpl.verify_recoverable_start_permit,
        side_effect=DamagedRunRecordError(str(run.id), error_type="AuditIntegrityError"),
    )
    read = Mock(spec=recovery_module._read_interruption, return_value=(interrupted_by, landscape_status == RunStatus.INTERRUPTED))
    monkeypatch.setattr(recovery_module, "_read_interruption", read)
    assert await coordinator._still_damaged(str(run.id)) is handed_over


@pytest.mark.parametrize(
    ("interval", "middle_gap", "continues"),
    [
        (timedelta(hours=2), timedelta(hours=2), False),
        (timedelta(hours=2), timedelta(days=1, seconds=-1), False),
        (timedelta(hours=2), timedelta(days=1), True),
        (timedelta(days=2), timedelta(days=2), True),
    ],
)
def test_a_day_between_leaderships_restarts_the_count(tmp_path: Path, interval: timedelta, middle_gap: timedelta, continues: bool) -> None:
    url = _landscape_with_run(tmp_path, "run-1")
    with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.begin() as connection:
        taken = datetime.now(UTC) - 18 * interval - middle_gap
        connection.execute(update(run_coordination_events_table).values(recorded_at=taken))
        for epoch in range(2, 21):
            taken += middle_gap if epoch == 11 else interval
            connection.execute(
                run_coordination_events_table.insert().values(
                    event_id=f"{epoch:064x}",
                    run_id="run-1",
                    worker_id=f"worker-{epoch}",
                    leader_epoch=epoch,
                    event_type="leader_acquire",
                    recorded_at=taken,
                )
            )
    # Isolate the leadership decision from the separate refusal for an incomplete source.
    observation = replace(observe_run(url, "run-1", create_tables=False), sources_complete=True)
    expected = None if continues else CONTINUATIONS_USED_UP
    assert recovery_module.ends_instead_of_continuing(observation, handovers=0) is expected


def test_a_damaged_time_in_the_history_a_run_is_judged_by_names_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whether a run still advances is read from its own leaderships, once it has had many."""
    url = _landscape_with_run(tmp_path, "run-1")
    with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.begin() as connection:
        connection.execute(text("UPDATE run_coordination_events SET recorded_at = 'no time'"))
    assert observe_run(url, "run-1", create_tables=False).advances
    monkeypatch.setattr(recovery_module, "RESUME_LEADER_EPOCH_CEILING", 1)
    with pytest.raises(DamagedRunRecordError) as caught:
        observe_run(url, "run-1", create_tables=False)
    assert (caught.value.run_id, caught.value.error_type) == ("run-1", "ValueError")


@pytest.mark.asyncio
async def test_a_deferred_run_is_not_looked_at_twice_in_a_pass_and_stays_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its audit store gave the visit no answer, so a second look in the same pass would only wait for it again."""
    run = Mock(spec=RunRecord, id=uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=None)
    execution = execution_service_double()
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    coordinator._set_aside(DamagedRunRecordError(str(run.id), error_type="ValueError"))
    deferral = RunRecoveryDeferred(RecoveryDeferralCause.AUDIT_STORE_UNANSWERED)
    monkeypatch.setattr(coordinator, "_recover_candidate", AsyncMock(spec=coordinator._recover_candidate, side_effect=deferral))
    assert await coordinator.recover() == {str(run.id)}
    sessions.read_recoverable_run_record.assert_not_awaited()
    execution.set_damaged_runs.assert_called_once_with({str(run.id): "ValueError"})


@pytest.mark.asyncio
@pytest.mark.parametrize("record", ["sound", "damaged", "nothing left to recover"])
async def test_the_hand_over_count_of_a_run_outside_the_candidates_follows_its_own_record(record: str) -> None:
    """A damaged record decides nothing about the count, and it does not end the pass."""
    run_id = str(uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=())
    sessions.read_recoverable_run_record = AsyncMock(
        spec=SessionServiceImpl.read_recoverable_run_record,
        return_value=Mock(spec=RunRecord) if record == "sound" else None,
        side_effect=DamagedRunRecordError(run_id, error_type="ValueError") if record == "damaged" else None,
    )
    coordinator = RunRecoveryCoordinator(
        sessions, execution_service_double(), Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False
    )
    coordinator._handed_over[run_id] = (4, 2)
    assert await coordinator.recover() == frozenset()
    assert coordinator._handed_over == ({} if record == "nothing left to recover" else {run_id: (4, 2)})


@pytest.mark.asyncio
async def test_a_lasting_error_at_the_row_of_a_run_outside_the_candidates_is_logged_once_and_the_pass_goes_on() -> None:
    """An error that is no damage belongs to that run too: its count stays, and the runs beside it are visited in every pass."""
    run_id, candidate = str(uuid4()), Mock(spec=RunRecord, id=uuid4())
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(candidate,))
    sessions.read_recoverable_run_record = AsyncMock(
        spec=SessionServiceImpl.read_recoverable_run_record, side_effect=RuntimeError("the read failed")
    )
    coordinator = RunRecoveryCoordinator(
        sessions, execution_service_double(), Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False
    )
    coordinator._handed_over[run_id] = (4, 2)
    visit = AsyncMock(spec=coordinator._recover_candidate)
    with pytest.MonkeyPatch.context() as patched, capture_logs() as logs:
        patched.setattr(coordinator, "_recover_candidate", visit)
        for _ in range(3):
            assert await coordinator.recover() == frozenset()
    assert visit.await_count == 3
    assert coordinator._handed_over == {run_id: (4, 2)}
    assert [(entry["event"], entry["run_id"], entry["error_type"]) for entry in logs] == [
        ("run_recovery_candidate_failed", run_id, "RuntimeError")
    ]


@pytest.mark.asyncio
async def test_another_cause_in_a_listed_run_is_reported_once_too() -> None:
    """The operator repaired the value that was named, and the record holds a second damaged one."""
    run_id = str(uuid4())
    causes = ("ValueError", "ValueError", "AuditIntegrityError", "AuditIntegrityError")
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(
        spec=SessionServiceImpl.list_recoverable_run_records,
        side_effect=[(DamagedRunRecordError(run_id, error_type=cause),) for cause in causes],
    )
    execution = execution_service_double()
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    with capture_logs() as logs:
        for _cause in causes:
            await coordinator.recover()
    assert [event["error_type"] for event in logs if event["event"] == "run_recovery_record_damaged"] == [
        "ValueError",
        "AuditIntegrityError",
    ]
    execution.set_damaged_runs.assert_called_with({run_id: "AuditIntegrityError"})


@pytest.mark.asyncio
async def test_a_listed_run_at_work_in_this_process_is_not_visited_and_leaves_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(spec=RunRecord, id=uuid4(), status="running")
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=run)
    execution = execution_service_double()
    execution.get_live_run_ids.side_effect = [frozenset(), {str(run.id)}]
    coordinator = RunRecoveryCoordinator(sessions, execution, Mock(spec=BlobServiceImpl), landscape_url="sqlite://", create_tables=False)
    visit = AsyncMock(
        spec=coordinator._recover_candidate,
        side_effect=lambda _run, *, early: coordinator._set_aside(DamagedRunRecordError(str(run.id), error_type="ValueError")),
    )
    monkeypatch.setattr(coordinator, "_recover_candidate", visit)
    observation = RecoveryObservation(RunStatus.RUNNING, True, None)
    monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    await coordinator.recover()
    execution.set_damaged_runs.assert_called_once_with({str(run.id): "ValueError"})
    await coordinator.recover()
    visit.assert_awaited_once()
    execution.set_damaged_runs.assert_called_with({})
