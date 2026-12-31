"""A terminal run whose closing steps failed is closed by recovery, with retries bounded by age."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import structlog
from sqlalchemy import Engine, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import StaticPool

from elspeth.contracts.blobs import BlobFinalizationResult
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.plugins.sinks._local_file_effects import LocalFilePreconditionError
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.contracts import FenceLossReason, RecoveryRequiredReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import _RepositoryRunMutations
from elspeth.web.execution.recovery import RecoveryObservation, RunRecoveryCoordinator, project_terminal
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import run_events_table, runs_table
from elspeth.web.sessions.protocol import RunRecord, SessionOperationMutationTransaction
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.helpers.session_fences import seed_live_operation_context
from tests.unit.web.blobs.test_service import _seed_active_run
from tests.unit.web.blobs.test_service_fencing import _insert_session
from tests.unit.web.execution.test_run_accounting_schemas import _fanout_accounting

_FAILURE_MESSAGE = "Some output files of this run could not be finalized; the problem has been logged for an operator."


def _failed_session_run() -> Mock:
    run = Mock(spec=RunRecord)
    run.id = UUID("11111111-1111-1111-1111-111111111111")
    run.status = "failed"
    run.error = "Run failed: sink unavailable"
    return run


def test_repaired_failed_event_uses_stored_error() -> None:
    """The closing repair (recovery's own populations) keeps the stored failure text."""
    # Imported here: the PostgreSQL settlement file imports this module, and it
    # must still collect on a base tree that has no repair function.
    from elspeth.web.execution.recovery import repair_terminal_event

    run = _failed_session_run()
    transaction = Mock(spec=SessionOperationMutationTransaction)
    assert repair_terminal_event(transaction, run=run, observation=RecoveryObservation(RunStatus.FAILED, False, _fanout_accounting()))
    event = transaction.runs.append_terminal_run_event_once.call_args.kwargs
    assert event["event_type"] == "failed"
    assert event["data"]["detail"] == run.error


def test_base_route_failed_event_keeps_base_detail() -> None:
    """Base's terminal projection of a Sessions-failed run writes base's event detail."""
    run = _failed_session_run()
    transaction = Mock(spec=SessionOperationMutationTransaction)
    project_terminal(transaction, run=run, observation=RecoveryObservation(RunStatus.FAILED, False, _fanout_accounting()))
    event = transaction.runs.append_terminal_run_event_once.call_args.kwargs
    assert event["event_type"] == "failed"
    assert event["data"]["detail"] == "Recovered authoritative failed Landscape run"
    transaction.runs.transition_run_status.assert_not_called()


# (status, prior_error, terminal_minutes, finalize_fails, rebind_ok, expected_saga, expected_error, events, log_event)
CLOSE_CASES = [
    pytest.param("cancelled", None, 14, False, True, "terminal", None, 1, None, id="retry-succeeds"),
    pytest.param("cancelled", None, 14, True, True, "cancel_pending", None, 1, "run_recovery_close_retry", id="young-failure-retried"),
    pytest.param(
        "cancelled", None, 16, True, True, "terminal", _FAILURE_MESSAGE, 1, "run_recovery_close_abandoned", id="old-failure-closed"
    ),
    pytest.param("cancelled", None, 16, True, False, "cancel_pending", None, 0, None, id="refused-rebind-not-counted"),
    pytest.param("failed", "engine said no", 16, False, True, "terminal", "engine said no", 1, None, id="failed-event-repaired"),
    pytest.param(
        "failed", "engine said no", 16, True, True, "terminal", "engine said no", 1, "run_recovery_close_abandoned", id="prior-error-kept"
    ),
    # A completed outcome's event needs Landscape accounting; with none
    # observed, the event cannot be repaired honestly. Past the window the run
    # fails closed as recovery_required with its outcome text untouched.
    pytest.param("completed", None, 14, False, True, "cancel_pending", None, 0, "run_recovery_close_retry", id="unrepairable-young"),
    pytest.param("completed", None, 16, False, True, "recovery_required", None, 0, "run_recovery_close_abandoned", id="unrepairable-old"),
]


async def run_close_case(
    engine: Engine,
    landscape_url: str,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    prior_error: str | None,
    terminal_minutes: int,
    finalize_fails: bool,
    rebind_ok: bool,
    expected_saga: str,
    expected_error: str | None,
    events: int,
    log_event: str | None,
    failure_type: type[Exception] = LocalFilePreconditionError,
) -> None:
    """Seed one terminal run with unfinished closing steps on ``engine`` and close it once."""
    sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session_id = _insert_session(engine)
    compose = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.COMPOSE)
    run_id = UUID(
        await _seed_active_run(
            engine,
            session_id,
            session_operation_context=compose,
            status="running",
            source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
        )
    )
    finished_at = datetime.now(UTC) - timedelta(minutes=terminal_minutes)
    with engine.begin() as conn:
        conn.execute(
            update(runs_table)
            .where(runs_table.c.id == str(run_id))
            .values(
                status=status,
                saga_state="cancel_pending",
                error=prior_error,
                finished_at=finished_at,
                cancel_requested_at=finished_at,
                cancellation_source="user",
                landscape_run_id=str(run_id),
            )
        )
    execute = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.EXECUTE)
    if not rebind_ok:

        def refuse(self: _RepositoryRunMutations, *, run_id: UUID) -> None:
            raise SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)

        monkeypatch.setattr(_RepositoryRunMutations, "rebind_run_ownership", refuse)
    blobs = Mock(spec=BlobServiceImpl)
    blobs.finalize_run_output_blobs = AsyncMock(
        spec=BlobServiceImpl.finalize_run_output_blobs,
        side_effect=failure_type("storage reconcile refused") if finalize_fails else None,
        return_value=BlobFinalizationResult(finalized=(), errors=()),
    )
    coordinator = RunRecoveryCoordinator(sessions, Mock(spec=ExecutionServiceImpl), blobs, landscape_url=landscape_url, create_tables=True)
    lease = Mock(spec=SessionOperationLease)
    lease.context = execute
    run = await sessions.get_run(run_id)
    # The age arithmetic needs an aware timestamp on every backend.
    assert run.finished_at is not None and run.finished_at.tzinfo is not None

    with structlog.testing.capture_logs() as logs:
        await coordinator._close_projected_run(run, RecoveryObservation(None, False, None), lease)

    with engine.connect() as conn:
        row = conn.execute(select(runs_table.c.saga_state, runs_table.c.error).where(runs_table.c.id == str(run_id))).one()
        event_count = conn.execute(
            select(func.count()).select_from(run_events_table).where(run_events_table.c.run_id == str(run_id))
        ).scalar_one()
        failed_event_data = (
            conn.execute(select(run_events_table.c.data).where(run_events_table.c.run_id == str(run_id))).scalar_one_or_none()
            if status == "failed"
            else None
        )
    assert (row.saga_state, row.error, event_count) == (expected_saga, expected_error, events)
    if status == "failed" and events:
        assert isinstance(failed_event_data, dict)
        assert failed_event_data["detail"] == prior_error
    # The stored shape (CHECKs and RunRecord invariants) is valid on this backend.
    final = await sessions.get_run(run_id)
    assert final.status == status
    expected_reason = RecoveryRequiredReason.UNKNOWN if expected_saga == "recovery_required" else None
    assert final.recovery_required_reason is expected_reason
    if rebind_ok:
        blobs.finalize_run_output_blobs.assert_awaited_once()
        assert blobs.finalize_run_output_blobs.await_args.kwargs["success"] is (status == "completed")
    else:
        blobs.finalize_run_output_blobs.assert_not_awaited()
    recorded = [entry["event"] for entry in logs if entry["event"].startswith("run_recovery_close")]
    assert recorded == ([] if log_event is None else [log_event])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "prior_error", "terminal_minutes", "finalize_fails", "rebind_ok", "expected_saga", "expected_error", "events", "log_event"),
    CLOSE_CASES,
)
async def test_close_projected_run_bounds_retries_by_terminal_age(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    prior_error: str | None,
    terminal_minutes: int,
    finalize_fails: bool,
    rebind_ok: bool,
    expected_saga: str,
    expected_error: str | None,
    events: int,
    log_event: str | None,
) -> None:
    engine = create_session_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    initialize_session_schema(engine)
    try:
        await run_close_case(
            engine,
            f"sqlite:///{tmp_path / 'l.db'}",
            monkeypatch,
            status,
            prior_error,
            terminal_minutes,
            finalize_fails,
            rebind_ok,
            expected_saga,
            expected_error,
            events,
            log_event,
        )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_close_projected_run_bounds_database_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_session_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    initialize_session_schema(engine)
    try:
        await run_close_case(
            engine,
            f"sqlite:///{tmp_path / 'l.db'}",
            monkeypatch,
            "cancelled",
            None,
            16,
            True,
            True,
            "terminal",
            _FAILURE_MESSAGE,
            1,
            "run_recovery_close_abandoned",
            SQLAlchemyError,
        )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_an_old_run_whose_file_store_gives_no_answer_is_not_closed_with_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the retry window too: the run waits for the store, and the pass puts it off."""
    engine = create_session_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    initialize_session_schema(engine)
    try:
        with pytest.raises(OSError, match="storage reconcile refused"):
            await run_close_case(
                engine, f"sqlite:///{tmp_path / 'l.db'}", monkeypatch, "cancelled", None, 16, True, True, "", None, 1, None, OSError
            )
        with engine.connect() as conn:
            assert conn.execute(select(runs_table.c.saga_state, runs_table.c.error)).one() == ("cancel_pending", None)
    finally:
        engine.dispose()
