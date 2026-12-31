"""A settlement whose abandon loses the race writes nothing and does not abort recovery."""

from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import structlog

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AbandonRefusedError, WriteLockHeldError
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution import recovery as recovery_module
from elspeth.web.execution.recovery import RecoveryObservation, RunRecoveryCoordinator
from elspeth.web.execution.service import ExecutionServiceImpl, WorkerRecoveryRefusalResult
from elspeth.web.execution.settlement import BUILD_CHANGED_IMPLEMENTATION, ENGINE_CANNOT_CONTINUE, MID_READ, RecoverySettlement
from elspeth.web.sessions.protocol import RunRecord, SessionOperationAuthority
from elspeth.web.sessions.service import SessionServiceImpl

_CHANGED = ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED
_SETTLED = WorkerRecoveryRefusalResult.SETTLED
_DEFERRED = WorkerRecoveryRefusalResult.DEFER_TO_RECOVERY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        # Another process (for example the operator CLI ``elspeth abandon``) holds the seat.
        AbandonRefusedError("run", "leader is live", cause=ResumeRefusalCause.LEADER_LIVE),
        # The run left RUNNING after observation.
        NonResumableRunError("run", "run is terminal", cause=ResumeRefusalCause.RUN_TERMINAL),
        # Another process holds the Landscape write lock past its busy timeout.
        WriteLockHeldError(run_id="run", workers=()),
    ],
    ids=["abandon-refused", "non-resumable", "write-lock-held"],
)
async def test_lost_abandon_race_defers_without_settling_or_finalizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    abandon = Mock(spec=recovery_module.abandon_leaderless_run, side_effect=refusal)
    observe = Mock(spec=recovery_module.observe_run)
    monkeypatch.setattr(recovery_module, "abandon_leaderless_run", abandon)
    monkeypatch.setattr(recovery_module, "observe_run", observe)
    authority = Mock(spec=SessionOperationAuthority)
    sessions = Mock(spec=SessionServiceImpl)
    sessions.session_operation_authority = authority
    blobs = Mock(spec=BlobServiceImpl)
    blobs.finalize_run_output_blobs = AsyncMock(spec=BlobServiceImpl.finalize_run_output_blobs)
    coordinator = RunRecoveryCoordinator(
        sessions,
        Mock(spec=ExecutionServiceImpl),
        blobs,
        landscape_url=f"sqlite:///{tmp_path / 'landscape.db'}",
        create_tables=True,
    )
    run = Mock(spec=RunRecord)
    run.id = uuid4()
    lease = Mock(spec=SessionOperationLease)

    with structlog.testing.capture_logs() as logs:
        await coordinator._settle_recovery(
            run,
            RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=False),
            lease,
            MID_READ,
        )

    abandon.assert_called_once()
    lease.guard_external_effect.assert_called_once_with()
    observe.assert_not_called()
    # The rebind (base's first write for a RUNNING row) is the only Sessions write.
    authority.mutate.assert_called_once()
    blobs.finalize_run_output_blobs.assert_not_awaited()
    lease.create_task.assert_not_called()
    deferred = [entry for entry in logs if entry["event"] == "run_recovery_settlement_deferred"]
    assert len(deferred) == 1
    assert deferred[0]["run_id"] == str(run.id)
    assert deferred[0]["exc_class"] == type(refusal).__name__


@pytest.mark.asyncio
async def test_resume_after_abandon_defers_settlement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    abandon = Mock(spec=recovery_module.abandon_leaderless_run)
    observe = Mock(
        spec=recovery_module.observe_run,
        return_value=RecoveryObservation(RunStatus.RUNNING, True, None, sources_complete=True),
    )
    monkeypatch.setattr(recovery_module, "abandon_leaderless_run", abandon)
    monkeypatch.setattr(recovery_module, "observe_run", observe)
    sessions = Mock(spec=SessionServiceImpl)
    blobs = Mock(spec=BlobServiceImpl)
    coordinator = RunRecoveryCoordinator(
        sessions,
        Mock(spec=ExecutionServiceImpl),
        blobs,
        landscape_url=f"sqlite:///{tmp_path / 'landscape.db'}",
        create_tables=True,
    )
    run = Mock(spec=RunRecord)
    run.id = uuid4()
    lease = Mock(spec=SessionOperationLease)
    with structlog.testing.capture_logs() as logs:
        await coordinator._settle_recovery(run, RecoveryObservation(RunStatus.RUNNING, False, None), lease, MID_READ)
    abandon.assert_called_once()
    observe.assert_called_once()
    # Only the rebind: no settlement is written.
    sessions.session_operation_authority.mutate.assert_called_once()
    assert [entry["landscape_status"] for entry in logs if entry["event"] == "run_recovery_settlement_deferred"] == ["running"]


@pytest.mark.asyncio
async def test_failure_after_abandon_is_not_settled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A CLI resume took the seat after this pass's abandon and failed: that failure stands; nothing is settled."""
    abandon = Mock(spec=recovery_module.abandon_leaderless_run)
    observe = Mock(
        spec=recovery_module.observe_run,
        return_value=RecoveryObservation(RunStatus.FAILED, False, None, sources_complete=False),
    )
    monkeypatch.setattr(recovery_module, "abandon_leaderless_run", abandon)
    monkeypatch.setattr(recovery_module, "observe_run", observe)
    sessions = Mock(spec=SessionServiceImpl)
    blobs = Mock(spec=BlobServiceImpl)
    coordinator = RunRecoveryCoordinator(
        sessions,
        Mock(spec=ExecutionServiceImpl),
        blobs,
        landscape_url=f"sqlite:///{tmp_path / 'landscape.db'}",
        create_tables=True,
    )
    run = Mock(spec=RunRecord)
    run.id = uuid4()
    lease = Mock(spec=SessionOperationLease)
    with structlog.testing.capture_logs() as logs:
        await coordinator._settle_recovery(run, RecoveryObservation(RunStatus.RUNNING, False, None), lease, MID_READ)
    abandon.assert_called_once()
    observe.assert_called_once()
    # Only the rebind: no settlement task, no outputs finalized.
    sessions.session_operation_authority.mutate.assert_called_once()
    lease.create_task.assert_not_called()
    blobs.finalize_run_output_blobs.assert_not_awaited()
    assert [entry["landscape_status"] for entry in logs if entry["event"] == "run_recovery_settlement_deferred"] == ["failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "observed"),
    [
        pytest.param("failed", False, id="failed"),
        pytest.param("cancelled", False, id="cancelled"),
        pytest.param("completed", False, id="completed"),
        # Control: an active run reaches the settlement decision.
        pytest.param("running", True, id="running-control"),
    ],
)
async def test_engine_refusal_never_settles_a_terminal_session_run(monkeypatch: pytest.MonkeyPatch, status: str, observed: bool) -> None:
    """Base routes a terminal row with a RUNNING Landscape run to ``recover_run``; its engine refusal keeps base's handling."""
    from elspeth.web.config import WebSettings

    run = Mock(spec=RunRecord)
    run.id = uuid4()
    run.status = status
    run.cancel_requested_at = None
    sessions = Mock(spec=SessionServiceImpl)
    sessions.get_run = AsyncMock(spec=SessionServiceImpl.get_run, return_value=run)
    execution = Mock(spec=ExecutionServiceImpl)
    execution._session_service = sessions
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_landscape_url.return_value = "sqlite://"
    execution._settings.landscape_passphrase = None
    observe = Mock(
        spec=recovery_module.observe_run, return_value=RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=True)
    )
    monkeypatch.setattr(recovery_module, "observe_run", observe)

    # A cause that gives a run no ending: the control declines after observing, without settling.
    settled = await ExecutionServiceImpl._settle_worker_recovery_refusal(
        execution, run.id, Mock(spec=SessionOperationLease), ResumeRefusalCause.UNCERTAIN_REMOTE_EFFECT
    )

    assert settled is WorkerRecoveryRefusalResult.DECLINED
    assert observe.called is observed
    execution._materialize_durable_cancellation.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement", [MID_READ, BUILD_CHANGED_IMPLEMENTATION], ids=["mid-read", "drift"])
async def test_refused_rebind_writes_nothing_to_landscape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settlement: RecoverySettlement
) -> None:
    """A RUNNING row whose rebind is refused is left as base leaves it: no takeover, no settlement."""
    abandon = Mock(spec=recovery_module.abandon_leaderless_run)
    observe = Mock(spec=recovery_module.observe_run)
    monkeypatch.setattr(recovery_module, "abandon_leaderless_run", abandon)
    monkeypatch.setattr(recovery_module, "observe_run", observe)
    sessions = Mock(spec=SessionServiceImpl)
    sessions.session_operation_authority = Mock(spec=SessionOperationAuthority)
    sessions.session_operation_authority.mutate.side_effect = SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)
    coordinator = RunRecoveryCoordinator(
        sessions,
        Mock(spec=ExecutionServiceImpl),
        Mock(spec=BlobServiceImpl),
        landscape_url=f"sqlite:///{tmp_path / 'landscape.db'}",
        create_tables=True,
    )
    run = Mock(spec=RunRecord)
    run.id = uuid4()
    lease = Mock(spec=SessionOperationLease)

    await coordinator._settle_recovery(run, RecoveryObservation(RunStatus.RUNNING, False, None), lease, settlement)

    sessions.session_operation_authority.mutate.assert_called_once()
    abandon.assert_not_called()
    observe.assert_not_called()
    lease.create_task.assert_not_called()


@pytest.mark.asyncio
async def test_engine_drift_refusal_settles_an_active_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """A drift refusal raised by the engine after submission settles the run without claiming an update."""
    from elspeth.web.config import WebSettings

    run = Mock(spec=RunRecord)
    run.id = uuid4()
    run.status = "running"
    run.cancel_requested_at = None
    sessions = Mock(spec=SessionServiceImpl)
    sessions.get_run = AsyncMock(spec=SessionServiceImpl.get_run, return_value=run)
    execution = Mock(spec=ExecutionServiceImpl)
    execution._session_service = sessions
    execution._blob_service = Mock(spec=BlobServiceImpl)
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_landscape_url.return_value = "sqlite://"
    execution._settings.landscape_passphrase = None
    observation = RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=True)
    monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    settle = AsyncMock(spec=RunRecoveryCoordinator._settle_recovery)
    monkeypatch.setattr(RunRecoveryCoordinator, "_settle_recovery", settle)
    lease = Mock(spec=SessionOperationLease)

    settled = await ExecutionServiceImpl._settle_worker_recovery_refusal(
        execution, run.id, lease, ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED
    )

    assert settled is WorkerRecoveryRefusalResult.SETTLED
    settle.assert_awaited_once()
    assert settle.await_args.args == (run, observation, lease, ENGINE_CANNOT_CONTINUE)


@pytest.mark.asyncio
@pytest.mark.parametrize("sources_complete", [True, False], ids=["sources-complete", "mid-read"])
async def test_a_refusal_without_an_engine_cause_on_a_running_run_keeps_recovery_required(
    monkeypatch: pytest.MonkeyPatch, sources_complete: bool
) -> None:
    """A precheck, envelope or late refusal on a run still running selects no settlement.

    Even a mid-read run (which an engine refusal would settle as interrupted
    mid-read) is left to the caller's recovery-required handling.
    """
    from elspeth.web.config import WebSettings

    run = Mock(spec=RunRecord)
    run.id = uuid4()
    run.status = "running"
    run.cancel_requested_at = None
    sessions = Mock(spec=SessionServiceImpl)
    sessions.get_run = AsyncMock(spec=SessionServiceImpl.get_run, return_value=run)
    execution = Mock(spec=ExecutionServiceImpl)
    execution._session_service = sessions
    execution._blob_service = Mock(spec=BlobServiceImpl)
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_landscape_url.return_value = "sqlite://"
    execution._settings.landscape_passphrase = None
    observation = RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=sources_complete)
    monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    settle = AsyncMock(spec=RunRecoveryCoordinator._settle_recovery)
    monkeypatch.setattr(RunRecoveryCoordinator, "_settle_recovery", settle)

    settled = await ExecutionServiceImpl._settle_worker_recovery_refusal(execution, run.id, Mock(spec=SessionOperationLease), None)

    assert settled is WorkerRecoveryRefusalResult.DECLINED
    settle.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("by_owner", "sources_complete", "cause", "result", "settlement"),
    [
        pytest.param(True, False, _CHANGED, _SETTLED, MID_READ, id="stopped-mid-read, engine-refusal"),
        pytest.param(True, False, None, _SETTLED, MID_READ, id="stopped-mid-read, other-refusal"),
        pytest.param(True, True, _CHANGED, _SETTLED, ENGINE_CANNOT_CONTINUE, id="stopped-after-reading, engine-refusal"),
        pytest.param(True, True, None, WorkerRecoveryRefusalResult.DECLINED, None, id="stopped-after-reading, other-refusal"),
        pytest.param(False, False, _CHANGED, _DEFERRED, None, id="interrupted-by-another, engine-refusal"),
        pytest.param(False, True, None, _DEFERRED, None, id="interrupted-by-another, other-refusal"),
    ],
)
async def test_a_refusal_to_continue_an_interrupted_run_is_decided_only_when_its_owner_stopped_it(
    monkeypatch: pytest.MonkeyPatch,
    by_owner: bool,
    sources_complete: bool,
    cause: ResumeRefusalCause | None,
    result: WorkerRecoveryRefusalResult,
    settlement: RecoverySettlement | None,
) -> None:
    """A run stopped in order was to be continued, so its refusal is decided as a running run's is.

    An interruption by another defers to the main route's own outcome.
    """
    from elspeth.web.config import WebSettings

    run = Mock(spec=RunRecord)
    run.id = uuid4()
    run.status = "running"
    run.cancel_requested_at = None
    sessions = Mock(spec=SessionServiceImpl)
    sessions.get_run = AsyncMock(spec=SessionServiceImpl.get_run, return_value=run)
    execution = Mock(spec=ExecutionServiceImpl)
    execution._session_service = sessions
    execution._blob_service = Mock(spec=BlobServiceImpl)
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_landscape_url.return_value = "sqlite://"
    execution._settings.landscape_passphrase = None
    observation = RecoveryObservation(RunStatus.INTERRUPTED, False, None, sources_complete=sources_complete)
    monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    owner_check = Mock(spec=recovery_module.interrupted_by_its_owner, return_value=by_owner)
    monkeypatch.setattr(recovery_module, "interrupted_by_its_owner", owner_check)
    settle = AsyncMock(spec=RunRecoveryCoordinator._settle_recovery)
    monkeypatch.setattr(RunRecoveryCoordinator, "_settle_recovery", settle)
    lease = Mock(spec=SessionOperationLease)

    settled = await ExecutionServiceImpl._settle_worker_recovery_refusal(execution, run.id, lease, cause)

    assert settled is result
    owner_check.assert_called_once()
    assert owner_check.call_args.args[1] == str(run.id)
    if settlement is not None:
        assert settle.await_args.args == (run, observation, lease, settlement)
    else:
        settle.assert_not_awaited()
