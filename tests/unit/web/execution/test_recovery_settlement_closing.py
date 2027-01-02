"""Recovery settlement yields to user intent and to immutable success, survives a crash mid-close, and never retries forever."""

import asyncio
import errno
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import StaticPool

from elspeth.contracts.blobs import BlobFinalizationResult
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.plugins.sinks._local_file_effects import LocalFilePreconditionError
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import _RepositoryRunMutations
from elspeth.web.coordination.run_recovery_authority import _recoverable_run_predicate
from elspeth.web.execution import recovery as recovery_module
from elspeth.web.execution.envelope import EnvelopeRecoveryReason, ExecutionEnvelopeRefused, PinnedSecretResolver, RunExecutionInput
from elspeth.web.execution.recovery import (
    _INTERRUPTION_LOOKUP_LEADERSHIPS,
    RecoveryObservation,
    RunOnHold,
    RunRecoveryCoordinator,
    _interruption_entry_point,
)
from elspeth.web.execution.service import ExecutionServiceImpl, WorkerRecoveryRefusalResult
from elspeth.web.execution.settlement import (
    BUILD_CHANGED_IMPLEMENTATION,
    ENDED_IN_AUDIT,
    MID_READ,
    POLICY_CHANGED,
    PROGRESS_UNUSABLE,
    RATE_LIMITS_CHANGED,
    RecoveryDeferralCause,
    RecoverySettlement,
    RunRecoveryDeferred,
    stored_recovery_settlement,
)
from elspeth.web.execution_lease_cleanup import ExecutionAcquisitionObligation, ExecutionLeaseReleaseRegistry
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import run_events_table, runs_table, session_operation_fences_table, sessions_table
from elspeth.web.sessions.protocol import DamagedRunRecordError, RunRecord, SessionOperationAuthority
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.run_payload_admission import WEB_POLICY, promoted
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.recovery_doubles import execution_service_double
from tests.helpers.secret_audit import scoped_secret_service_without_secrets
from tests.helpers.session_fences import seed_live_operation_context
from tests.helpers.start_permits import store_issued_permit
from tests.unit.web.blobs.test_service import _seed_active_run
from tests.unit.web.blobs.test_service_fencing import _insert_session
from tests.unit.web.execution.test_run_accounting_schemas import _fanout_accounting
from tests.unit.web.execution.test_service import _worker_args

execution_fixture = execution_custody.execution_fixture

_FAILURE_MESSAGE = "Some output files of this run could not be finalized; the problem has been logged for an operator."
_NOT_STARTED = "Not started. ELSPETH was updated before this run began, and nothing was processed. Start it again."
_SOURCE = {"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"}


@dataclass
class _World:
    engine: Engine
    sessions: SessionServiceImpl
    run_id: UUID
    blobs: Mock
    coordinator: RunRecoveryCoordinator
    lease: Mock
    execution: Mock
    landscape_url: str

    def row(self):
        with self.engine.connect() as conn:
            return conn.execute(select(runs_table).where(runs_table.c.id == str(self.run_id))).one()

    def event_count(self) -> int:
        with self.engine.connect() as conn:
            return int(
                conn.execute(
                    select(func.count()).select_from(run_events_table).where(run_events_table.c.run_id == str(self.run_id))
                ).scalar_one()
            )

    def selected_by_discovery(self) -> bool:
        """The discovery predicate alone (live-lease filtering is a separate concern)."""
        with self.engine.connect() as conn:
            found = conn.execute(
                select(runs_table.c.id).where(runs_table.c.id == str(self.run_id), _recoverable_run_predicate())
            ).one_or_none()
        return found is not None

    def set_row(self, **values: object) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.id == str(self.run_id)).values(**values))


@pytest.fixture
def world_factory(tmp_path: Path) -> Iterator[Callable[..., Awaitable[_World]]]:
    engines: list[Engine] = []

    async def build(*, status: str, finalize_fails: bool, error_type: type[Exception] = LocalFilePreconditionError) -> _World:
        engine = create_session_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
        engines.append(engine)
        initialize_session_schema(engine)
        sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
        session_id = _insert_session(engine)
        compose = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.COMPOSE)
        run_id = UUID(await _seed_active_run(engine, session_id, session_operation_context=compose, status=status, source=_SOURCE))
        with engine.begin() as conn:
            store_issued_permit(conn, str(run_id))
        if status == "running":
            # A started run's saga, as the worker leaves it.
            with engine.begin() as conn:
                conn.execute(update(runs_table).where(runs_table.c.id == str(run_id)).values(saga_state="running"))
        execute = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.EXECUTE)
        blobs = Mock(spec=BlobServiceImpl)
        blobs.finalize_run_output_blobs = AsyncMock(
            spec=BlobServiceImpl.finalize_run_output_blobs,
            side_effect=error_type("storage reconcile refused") if finalize_fails else None,
            return_value=BlobFinalizationResult(finalized=(), errors=()),
        )
        execution = execution_service_double()
        landscape_url = f"sqlite:///{tmp_path / 'l.db'}"
        coordinator = RunRecoveryCoordinator(sessions, execution, blobs, landscape_url=landscape_url, create_tables=True)
        lease = Mock(spec=SessionOperationLease)
        lease.context = execute
        # A real task, as the lease schedules one, so the shielded await runs it.
        lease.create_task.side_effect = lambda coroutine, *, name=None: asyncio.ensure_future(coroutine)
        return _World(engine, sessions, run_id, blobs, coordinator, lease, execution, landscape_url)

    yield build
    for engine in engines:
        engine.dispose()


async def _recover_once(
    world: _World, monkeypatch: pytest.MonkeyPatch, observation: RecoveryObservation, then: RecoveryObservation | None = None
) -> None:
    """One production recovery pass for the world's run: ``_recover_candidate``, with Landscape observed as given.

    ``then`` is what a re-observation later in the same pass sees.
    """
    observe = (
        Mock(spec=recovery_module.observe_run, return_value=observation)
        if then is None
        else Mock(spec=recovery_module.observe_run, side_effect=[observation, then])
    )
    monkeypatch.setattr(recovery_module, "observe_run", observe)
    monkeypatch.setattr(SessionOperationLease, "acquire", AsyncMock(spec=SessionOperationLease.acquire, return_value=world.lease))
    monkeypatch.setattr(
        recovery_module,
        "close_execute_lease_before_transfer",
        AsyncMock(spec=recovery_module.close_execute_lease_before_transfer),
    )
    obligation = Mock(spec=ExecutionAcquisitionObligation)
    obligation.completion_required = False
    world.execution.execution_lease_release_registry = Mock(spec=ExecutionLeaseReleaseRegistry)
    world.execution.execution_lease_release_registry.admit.return_value = obligation
    await world.coordinator._recover_candidate(await world.sessions.get_run(world.run_id))


def _admitted_input(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A queued run's durable execution input exists (admission writes it with the run)."""
    monkeypatch.setattr(
        world.sessions,
        "get_run_execution_input",
        AsyncMock(spec=SessionServiceImpl.get_run_execution_input, return_value=Mock(spec=RunExecutionInput)),
    )


def _envelope_refusing_recover_run(world: _World, reason: EnvelopeRecoveryReason) -> None:
    """``recover_run`` reaches its restore and the envelope refuses with ``reason``.

    The real ``recover_run`` passes the refusal to its settle callback only after
    every check it makes before a restore (admission included); the order itself
    is pinned with the real method in ``test_recovery_coordinator``.
    """

    async def recover_run(run: RunRecord, lease: SessionOperationLease, *, resume_existing: bool, settle_envelope_refusal=None) -> bool:
        assert settle_envelope_refusal is not None, "this branch has no drift step"
        if not await settle_envelope_refusal(ExecutionEnvelopeRefused(reason)):
            raise AssertionError("the envelope refusal selected no settlement")
        return False

    world.execution.recover_run = AsyncMock(spec=ExecutionServiceImpl.recover_run, side_effect=recover_run)


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status", ["running", "pending"])
async def test_user_cancel_after_snapshot_wins_over_settlement(world_factory, monkeypatch: pytest.MonkeyPatch, initial_status: str) -> None:
    world = await world_factory(status=initial_status, finalize_fails=False)
    run = await world.sessions.get_run(world.run_id)
    cancelled_at = datetime.now(UTC)
    # The user's cancel request lands after recovery read the run and rebound it,
    # before the settlement transaction (``running``: cancel_pending; ``pending``:
    # cancelled before the start permit).
    user_cancel = (
        {"cancel_requested_at": cancelled_at, "cancellation_source": "user", "saga_state": "cancel_pending"}
        if initial_status == "running"
        else {
            "cancel_requested_at": cancelled_at,
            "cancellation_source": "user",
            "saga_state": "terminal_cancelled",
            "status": "cancelled",
            "finished_at": cancelled_at,
        }
    )

    async def cancel_lands(*_args: object) -> None:
        world.set_row(**user_cancel)

    monkeypatch.setattr(world.coordinator, "_reconcile_token_usage", cancel_lands)

    with structlog.testing.capture_logs() as logs:
        await world.coordinator._settle_recovery(run, RecoveryObservation(None, False, None), world.lease, MID_READ)

    row = world.row()
    expected_status = "running" if initial_status == "running" else "cancelled"
    assert (row.status, row.cancellation_source, row.error, row.recovery_required_reason) == (expected_status, "user", None, None)
    assert world.event_count() == 0
    world.blobs.finalize_run_output_blobs.assert_not_awaited()
    deferred = [entry for entry in logs if entry["event"] == "run_recovery_settlement_deferred"]
    assert [entry["exc_class"] for entry in deferred] == ["RecoverySettlementSupersededError"]


@pytest.mark.asyncio
async def test_user_cancel_superseding_an_interrupted_settlement_leaves_the_real_lease_clean(
    world_factory, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    """An interrupted run settles in a lease-owned task; a user cancel that supersedes it fails nothing.

    The registered EXECUTE lease observes every owned task at close and
    records each failure (which requests a process shutdown), so a superseded
    settlement must complete that task rather than fail it: no failure is
    recorded, close raises nothing, and the run stays a candidate for the
    user-cancel path.
    """
    world = await world_factory(status="running", finalize_fails=False)
    _interrupted_landscape_run(world)
    run = await world.sessions.get_run(world.run_id)
    # The seeded owner's EXECUTE fence has expired: recovery acquires its own.
    with world.engine.begin() as conn:
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == str(run.session_id))
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    registry = execution_fixture.registry(asyncio.get_running_loop())
    lease = await execution_fixture.acquire(
        registry,
        world.sessions.session_operation_authority,
        session_id=run.session_id,
        owner_instance_id="recovery-settlement-test",
        lease_seconds=30,
    )
    execution_fixture.track_route_lease(lease)

    async def cancel_lands(*_args: object) -> None:
        world.set_row(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")

    monkeypatch.setattr(world.coordinator, "_reconcile_token_usage", cancel_lands)
    reconcile = world.coordinator._reconcile_resumable_terminal
    returned: list[object] = []

    def record_result(*args: Any) -> bool:
        # The awaiter only truth-tests this result, and the EXECUTE close
        # ignores returned values, so its exact type is asserted here.
        result = reconcile(*args)
        returned.append(result)
        return result

    monkeypatch.setattr(world.coordinator, "_reconcile_resumable_terminal", record_result)

    try:
        with structlog.testing.capture_logs() as logs:
            await world.coordinator._settle_recovery(
                run, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting()), lease, MID_READ
            )
    finally:
        closing = asyncio.ensure_future(lease.close())
        await asyncio.wait({closing})

    assert [(type(result), result) for result in returned] == [(bool, True)]
    assert registry.observe_ready() == ()
    assert closing.exception() is None
    assert lease.closed
    row = world.row()
    assert (row.status, row.saga_state, row.cancellation_source, row.error, row.recovery_required_reason) == (
        "running",
        "cancel_pending",
        "user",
        None,
        None,
    )
    assert world.event_count() == 0
    world.blobs.finalize_run_output_blobs.assert_not_awaited()
    deferred = [entry for entry in logs if entry["event"] == "run_recovery_settlement_deferred"]
    assert [(entry["run_id"], entry["exc_class"]) for entry in deferred] == [(str(world.run_id), "RecoverySettlementSupersededError")]
    assert world.selected_by_discovery()


@pytest.mark.asyncio
@pytest.mark.parametrize("asked_for", ["payload-root", "outputs"])
async def test_no_answer_under_the_held_seat_reaches_the_pass_and_is_no_failure_of_the_lease(
    world_factory, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody, asked_for: str
) -> None:
    """The real EXECUTE lease closes sound, nothing is recorded as failed, and the run stays for the next pass."""
    world = await world_factory(status="running", finalize_fails=asked_for == "outputs", error_type=OSError)
    _interrupted_landscape_run(world)
    if asked_for == "payload-root":
        unread = PayloadBindingError("the payload root's record could not be read")
        unread.__cause__ = OSError(errno.ESTALE, "stale file handle")
        refusing = Mock(spec=ExecutionServiceImpl.recovery_payload_binding, side_effect=unread)
        monkeypatch.setattr(world.execution, "recovery_payload_binding", refusing)
    run = await world.sessions.get_run(world.run_id)
    with world.engine.begin() as conn:
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == str(run.session_id))
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    registry = execution_fixture.registry(asyncio.get_running_loop())
    lease = await execution_fixture.acquire(
        registry,
        world.sessions.session_operation_authority,
        session_id=run.session_id,
        owner_instance_id="recovery-settlement-test",
        lease_seconds=30,
    )
    execution_fixture.track_route_lease(lease)
    try:
        with structlog.testing.capture_logs() as logs, pytest.raises((OSError, PayloadBindingError)) as no_answer:
            await world.coordinator._settle_recovery(
                run, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting()), lease, MID_READ
            )
    finally:
        closing = asyncio.ensure_future(lease.close())
        await asyncio.wait({closing})

    assert closing.exception() is None
    assert lease.closed
    assert recovery_module.recovery_deferral_cause(no_answer.value) is RecoveryDeferralCause.FILE_STORE_UNANSWERED
    row = world.row()
    # The payload root is asked before anything is written, the outputs after the settlement landed.
    assert (row.status, row.error) == (
        ("running", None) if asked_for == "payload-root" else ("cancelled", MID_READ.told_with(rows_written=False).message)
    )
    assert row.saga_state == "running"
    assert not [entry for entry in logs if entry["event"].startswith("run_recovery_close")]
    assert world.selected_by_discovery()


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve", [True, False], ids=["killed-preserved", "drained-finalized"])
async def test_crash_between_settlement_and_close_converges_on_next_pass(
    world_factory, monkeypatch: pytest.MonkeyPatch, preserve: bool
) -> None:
    world = await world_factory(status="running", finalize_fails=False)
    original = _RepositoryRunMutations.mark_recovery_outputs_finalized
    crashes = [RuntimeError("process died before closing the saga")]

    def crash_once(self: _RepositoryRunMutations, *, run_id: UUID, finalize_failure: str | None) -> None:
        if crashes:
            raise crashes.pop()
        original(self, run_id=run_id, finalize_failure=finalize_failure)

    monkeypatch.setattr(_RepositoryRunMutations, "mark_recovery_outputs_finalized", crash_once)
    if preserve:
        # Recovery's own abandon, then the reconciliation leadership its settlement held.
        _abandoned_landscape_run(world.landscape_url, str(world.run_id), later_leaderships=1)
    else:
        _interrupted_landscape_run(world)
    observation = RecoveryObservation(None, False, None)

    with pytest.raises(RuntimeError, match="process died"):
        await world.coordinator._reconcile_terminal(
            await world.sessions.get_run(world.run_id), observation, world.lease, MID_READ, preserve_outputs=preserve
        )
    crashed = world.row()
    assert (crashed.status, crashed.saga_state, crashed.error, crashed.cancellation_source) == (
        "cancelled",
        "running",
        MID_READ.message,
        "reconciler",
    )
    assert world.event_count() == 1
    assert world.selected_by_discovery()

    # The next pass, on the production route: the settled row is Sessions
    # terminal and Landscape still shows the interruption (and, for a run
    # recovery took over, the abandon that wrote it).
    await _recover_once(
        world,
        monkeypatch,
        RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=False),
    )

    closed = world.row()
    assert (closed.status, closed.saga_state, closed.error, closed.recovery_required_reason) == (
        "cancelled",
        "terminal",
        MID_READ.message,
        "incomplete_source",
    )
    assert world.event_count() == 1
    assert world.blobs.finalize_run_output_blobs.await_count == (0 if preserve else 2)
    assert not world.selected_by_discovery()


@pytest.mark.asyncio
async def test_reentry_keeps_first_settlement_when_cause_changes(world_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(
        status="cancelled",
        saga_state="running",
        finished_at=datetime.now(UTC),
        error=BUILD_CHANGED_IMPLEMENTATION.message,
        cancellation_source="reconciler",
        recovery_required_reason=BUILD_CHANGED_IMPLEMENTATION.reason.value,
    )
    # A later pass would now see a different cause; the settled row never asks.
    _envelope_refusing_recover_run(world, EnvelopeRecoveryReason.RUNTIME_CHANGED)
    await _recover_once(world, monkeypatch, RecoveryObservation(None, False, None))
    row = world.row()
    assert (row.status, row.saga_state, row.error, row.recovery_required_reason, row.cancellation_source) == (
        "cancelled",
        "terminal",
        BUILD_CHANGED_IMPLEMENTATION.message,
        BUILD_CHANGED_IMPLEMENTATION.reason.value,
        "reconciler",
    )
    world.execution.recover_run.assert_not_called()
    assert world.event_count() == 1


@pytest.mark.asyncio
async def test_archived_terminal_cancel_pending_is_not_scanned(world_factory) -> None:
    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(status="cancelled", saga_state="cancel_pending", finished_at=datetime.now(UTC))
    assert world.selected_by_discovery()
    session_id = world.row().session_id
    with world.engine.begin() as conn:
        conn.execute(update(sessions_table).where(sessions_table.c.id == session_id).values(archived_at=datetime.now(UTC)))
    assert not world.selected_by_discovery()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [LocalFilePreconditionError, SQLAlchemyError], ids=["storage", "database"])
@pytest.mark.parametrize(
    ("settled_minutes_ago", "expected_saga", "log_event"),
    [
        (None, "cancel_pending", "run_recovery_close_retry"),
        (14, "running", "run_recovery_close_retry"),
        (16, "terminal", "run_recovery_close_abandoned"),
    ],
    ids=["first-pass", "young-retry", "old-closed"],
)
async def test_settlement_finalize_failure_is_bounded_by_age(
    world_factory,
    monkeypatch: pytest.MonkeyPatch,
    settled_minutes_ago: int | None,
    expected_saga: str,
    log_event: str,
    error_type: type[Exception],
) -> None:
    """A queued run settled ``build_changed`` (no Landscape run, outputs finalized) under a persistent fault.

    Every pass is a production pass. The first settles and fails to finalize;
    a later one finds the settled row (Sessions terminal, saga ``running``)
    and retries inside the window, then closes it: never raises out of recovery.
    """
    world = await world_factory(status="running", finalize_fails=True, error_type=error_type)
    _admitted_input(world, monkeypatch)
    _envelope_refusing_recover_run(world, EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED)
    if settled_minutes_ago is not None:
        # A settlement that committed on an earlier pass and failed to finalize.
        settled_at = datetime.now(UTC) - timedelta(minutes=settled_minutes_ago)
        world.set_row(
            status="cancelled",
            finished_at=settled_at,
            error=BUILD_CHANGED_IMPLEMENTATION.message,
            cancellation_source="reconciler",
            recovery_required_reason=BUILD_CHANGED_IMPLEMENTATION.reason.value,
        )

    with structlog.testing.capture_logs() as logs:
        await _recover_once(world, monkeypatch, RecoveryObservation(None, False, None))

    row = world.row()
    # The settlement's own message stays; the failure text never replaces it.
    expected_message = BUILD_CHANGED_IMPLEMENTATION.message if settled_minutes_ago is not None else _NOT_STARTED
    assert (row.status, row.saga_state, row.error) == ("cancelled", expected_saga, expected_message)
    assert world.event_count() == 1
    assert [entry["event"] for entry in logs if entry["event"].startswith("run_recovery_close")] == [log_event]
    # Only the first pass reaches the restore (and its refusal); a settled row takes the close.
    assert world.execution.recover_run.await_count == (1 if settled_minutes_ago is None else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("settled_minutes_ago", [None, 60 * 24 * 7], ids=["first-pass", "a-week-later"])
async def test_a_settled_run_waits_for_a_file_store_that_gives_no_answer(
    world_factory, monkeypatch: pytest.MonkeyPatch, settled_minutes_ago: int | None
) -> None:
    """The settlement stands; its closing step is put off at any age and never recorded as failed."""
    world = await world_factory(status="running", finalize_fails=True, error_type=OSError)
    _admitted_input(world, monkeypatch)
    _envelope_refusing_recover_run(world, EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED)
    if settled_minutes_ago is not None:
        world.set_row(
            status="cancelled",
            finished_at=datetime.now(UTC) - timedelta(minutes=settled_minutes_ago),
            error=BUILD_CHANGED_IMPLEMENTATION.message,
            cancellation_source="reconciler",
            recovery_required_reason=BUILD_CHANGED_IMPLEMENTATION.reason.value,
        )

    with structlog.testing.capture_logs() as logs, pytest.raises(OSError) as no_answer:
        await _recover_once(world, monkeypatch, RecoveryObservation(None, False, None))
    # What the pass puts off, and asks again.
    assert recovery_module.file_store_did_not_answer(no_answer.value)

    row = world.row()
    if settled_minutes_ago is None:
        assert (row.status, row.saga_state, row.error) == ("cancelled", "cancel_pending", _NOT_STARTED)
    else:
        assert (row.status, row.saga_state, row.error) == ("cancelled", "running", BUILD_CHANGED_IMPLEMENTATION.message)
    assert not [entry for entry in logs if entry["event"].startswith("run_recovery_close")]


@pytest.mark.asyncio
async def test_late_cancel_never_overrides_a_successful_engine_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, execution_fixture: ExecutionTestCustody
) -> None:
    from tests.unit.web.execution.test_session_operation_lease import _execution_service

    session_id = uuid4()
    observed = execution_fixture.observe_authority(session_id)
    engine = observed.authority._engine
    compose = observed.authority.acquire(
        session_id=session_id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="recovery-seed", lease_seconds=30
    )
    try:
        run_id = UUID(await _seed_active_run(engine, session_id, session_operation_context=compose, status="running", source=_SOURCE))
    finally:
        observed.authority.release(compose)
    # The engine finished (Landscape COMPLETED) and the owner died before the
    # Sessions projection; the user's cancel landed on the stuck-looking row.
    with engine.begin() as conn:
        conn.execute(
            update(runs_table)
            .where(runs_table.c.id == str(run_id))
            .values(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
        )
    actual_sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    run = await actual_sessions.get_run(run_id)
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    sessions.read_recoverable_run_record = AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, return_value=run)
    sessions.session_operation_authority = observed.authority
    sessions.session_operation_owner_instance_id = "recoverer"
    sessions.session_operation_lease_seconds = 30
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    recover_run = AsyncMock(spec=execution.recover_run, return_value=False)
    monkeypatch.setattr(execution, "recover_run", recover_run)
    original_acquire = SessionOperationLease.acquire

    async def track_acquire(
        cls: type[SessionOperationLease], authority: SessionOperationAuthority, /, **kwargs: Any
    ) -> SessionOperationLease:
        lease = await original_acquire(authority, **kwargs)
        execution_fixture.track_route_lease(lease)
        return lease

    monkeypatch.setattr(SessionOperationLease, "acquire", classmethod(track_acquire))
    monkeypatch.setattr(
        recovery_module,
        "observe_run",
        Mock(spec=recovery_module.observe_run, return_value=RecoveryObservation(RunStatus.COMPLETED, False, _fanout_accounting())),
    )
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url="sqlite://", create_tables=False
    )

    await coordinator.recover()

    recover_run.assert_not_awaited()
    with engine.connect() as conn:
        row = conn.execute(select(runs_table.c.status, runs_table.c.saga_state).where(runs_table.c.id == str(run_id))).one()
    assert (row.status, row.saga_state) == ("completed", "terminal")


_TERMINAL_CASES = [
    pytest.param("cancelled", None, None, id="cancelled-no-landscape"),
    pytest.param("failed", "Run failed: sink unavailable", RunStatus.FAILED, id="failed"),
    pytest.param("failed", "Run failed: sink unavailable", RunStatus.RUNNING, id="failed-landscape-mid-read"),
    pytest.param("completed", None, RunStatus.COMPLETED, id="completed"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error", "landscape_status"), _TERMINAL_CASES)
async def test_stuck_user_cancelled_terminal_run_is_closed_by_recover(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    execution_fixture: ExecutionTestCustody,
    status: str,
    error: str | None,
    landscape_status: RunStatus | None,
) -> None:
    """A user cancel on a run whose owner died after the terminal status and before the closing steps.

    Rows an older build left this way were never revisited. Production writes
    no output blob rows (no caller of ``reserve_pending_output_blob``), so the
    run has none: recovery writes the one terminal event, closes the saga and
    leaves the outcome as recorded.
    """
    from tests.unit.web.execution.test_session_operation_lease import _execution_service

    session_id = uuid4()
    observed = execution_fixture.observe_authority(session_id)
    engine = observed.authority._engine
    compose = observed.authority.acquire(
        session_id=session_id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="recovery-seed", lease_seconds=30
    )
    try:
        run_id = UUID(await _seed_active_run(engine, session_id, session_operation_context=compose, status="running", source=_SOURCE))
    finally:
        observed.authority.release(compose)
    with engine.begin() as conn:
        conn.execute(
            update(runs_table)
            .where(runs_table.c.id == str(run_id))
            .values(
                cancel_requested_at=datetime.now(UTC),
                cancellation_source="user",
                saga_state="cancel_pending",
                status=status,
                error=error,
                finished_at=datetime.now(UTC),
                # A run the engine started carries its Landscape id; one cancelled before any Landscape run does not.
                landscape_run_id=None if landscape_status is None else str(run_id),
            )
        )
    actual_sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    sessions = Mock(spec=SessionServiceImpl)
    sessions.list_recoverable_run_records = AsyncMock(
        spec=SessionServiceImpl.list_recoverable_run_records, side_effect=actual_sessions.list_recoverable_run_records
    )
    sessions.read_recoverable_run_record = actual_sessions.read_recoverable_run_record
    sessions.session_operation_authority = observed.authority
    sessions.session_operation_owner_instance_id = "recoverer"
    sessions.session_operation_lease_seconds = 30
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    recover_run = AsyncMock(spec=execution.recover_run, return_value=False)
    monkeypatch.setattr(execution, "recover_run", recover_run)
    original_acquire = SessionOperationLease.acquire

    async def track_acquire(
        cls: type[SessionOperationLease], authority: SessionOperationAuthority, /, **kwargs: Any
    ) -> SessionOperationLease:
        lease = await original_acquire(authority, **kwargs)
        execution_fixture.track_route_lease(lease)
        return lease

    monkeypatch.setattr(SessionOperationLease, "acquire", classmethod(track_acquire))
    observation = (
        RecoveryObservation(None, False, None)
        if landscape_status is None
        else RecoveryObservation(landscape_status, False, _fanout_accounting(), sources_complete=False)
    )
    monkeypatch.setattr(recovery_module, "observe_run", Mock(spec=recovery_module.observe_run, return_value=observation))
    abandon = Mock(spec=recovery_module.abandon_leaderless_run, side_effect=AssertionError("terminal Sessions run must not be abandoned"))
    monkeypatch.setattr(recovery_module, "abandon_leaderless_run", abandon)
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url="sqlite://", create_tables=False
    )

    def selected() -> bool:
        with engine.connect() as conn:
            found = conn.execute(select(runs_table.c.id).where(runs_table.c.id == str(run_id), _recoverable_run_predicate())).one_or_none()
        return found is not None

    assert selected()

    await coordinator.recover()

    recover_run.assert_not_awaited()
    abandon.assert_not_called()
    with engine.connect() as conn:
        row = conn.execute(select(runs_table).where(runs_table.c.id == str(run_id))).one()
        events = conn.execute(select(run_events_table.c.event_type).where(run_events_table.c.run_id == str(run_id))).scalars().all()
    assert (row.status, row.saga_state, row.error, row.cancellation_source) == (status, "terminal", error, "user")
    assert list(events) == [status]
    assert not selected()


_NEUTRAL_RUNTIME_MESSAGE = "The runtime environment changed while this run was in progress, and the run cannot continue; run it again."


def _forbid(world: _World, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Fail the test if a terminal row reaches 1a's abandon, settlement or close steps; returns the abandon spy."""
    abandon = Mock(spec=recovery_module.abandon_leaderless_run, side_effect=AssertionError("terminal Sessions run must not be abandoned"))
    monkeypatch.setattr(recovery_module, "abandon_leaderless_run", abandon)
    monkeypatch.setattr(
        world.coordinator,
        "_settle_recovery",
        AsyncMock(spec=world.coordinator._settle_recovery, side_effect=AssertionError("terminal Sessions run must not be settled")),
    )
    return abandon


def _interrupted_landscape_run(world: _World, *, later_leaderships: int = 0) -> None:
    """A real Landscape run for the world's run, interrupted by its owner, with its seat released, then held ``later_leaderships`` times by reconciliation."""
    from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
    from elspeth.core.landscape.database import LandscapeDB
    from tests.fixtures.landscape import leader_token_for, make_factory

    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id=run_id)
        owner = leader_token_for(db, run_id)
        factory.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=owner)
        factory.run_coordination.release_seat(token=owner)
        for _ in range(later_leaderships):
            token = factory.run_coordination.acquire_reconciliation_leadership(
                run_id=run_id,
                worker_id=mint_worker_id(run_id),
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                expected_status=RunStatus.INTERRUPTED,
            )
            factory.run_coordination.release_seat(token=token)


def _abandoned_landscape_run(landscape_url: str, run_id: str, *, later_leaderships: int, exports_first: int = 0) -> None:
    """A real Landscape run interrupted by ``abandon_leaderless_run``, then held ``exports_first`` times by export and ``later_leaderships`` times by reconciliation.

    Recovery's own settlement leaves one reconciliation leadership after its
    abandon; the operator CLI's abandon leaves none.
    """
    from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
    from tests.fixtures.landscape import expire_leader_seat, make_factory

    with LandscapeDB.from_url(landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id=run_id)
        expire_leader_seat(db, run_id)
        abandon_leaderless_run(db, run_id)
        for _ in range(exports_first):
            token = factory.run_coordination.acquire_export_leadership(
                run_id=run_id,
                worker_id=mint_worker_id(run_id),
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            )
            factory.run_coordination.release_seat(token=token)
        for _ in range(later_leaderships):
            token = factory.run_coordination.acquire_reconciliation_leadership(
                run_id=run_id,
                worker_id=mint_worker_id(run_id),
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                expected_status=RunStatus.INTERRUPTED,
            )
            factory.run_coordination.release_seat(token=token)


@pytest.mark.asyncio
async def test_runtime_change_settles_a_queued_run_with_the_neutral_message(world_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real selection path: the envelope refuses RUNTIME_CHANGED and the settlement writer stores it."""
    world = await world_factory(status="pending", finalize_fails=False)
    _admitted_input(world, monkeypatch)
    _envelope_refusing_recover_run(world, EnvelopeRecoveryReason.RUNTIME_CHANGED)

    await _recover_once(world, monkeypatch, RecoveryObservation(None, False, None))

    row = world.row()
    assert (row.status, row.saga_state, row.cancellation_source, row.recovery_required_reason, row.error) == (
        "cancelled",
        "terminal",
        "reconciler",
        "compatibility_mismatch",
        _NEUTRAL_RUNTIME_MESSAGE,
    )
    assert stored_recovery_settlement(status=row.status, cancellation_source=row.cancellation_source) == "stopped_by_system"
    world.execution.recover_run.assert_awaited_once()
    assert world.execution.recover_run.await_args.kwargs["resume_existing"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("landscape_status", "accounting"),
    [
        pytest.param(RunStatus.RUNNING, False, id="refused-on-resume"),
        # ``_settle_admission_refusal`` completed Landscape FAILED, then the
        # process died before ``complete_admission_refusal``: base retries the
        # refusal settlement, never the plain terminal reconcile.
        pytest.param(RunStatus.FAILED, True, id="crashed-after-landscape-failed"),
    ],
)
async def test_admission_refusal_pending_takes_base_route(
    world_factory, monkeypatch: pytest.MonkeyPatch, landscape_status: RunStatus, accounting: bool
) -> None:
    """Its only writer stores status ``failed`` with the saga; base hands it to ``recover_run``, which settles the refusal."""
    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(
        status="failed",
        saga_state="admission_refusal_pending",
        error="Run admission refused: policy changed",
        finished_at=datetime.now(UTC),
        landscape_run_id=str(world.run_id),
    )
    world.execution.recover_run = AsyncMock(spec=ExecutionServiceImpl.recover_run, return_value=False)
    abandon = _forbid(world, monkeypatch)
    close = AsyncMock(spec=world.coordinator._close_projected_run)
    monkeypatch.setattr(world.coordinator, "_close_projected_run", close)
    seat = Mock(spec=world.coordinator._reconcile_resumable_terminal)
    monkeypatch.setattr(world.coordinator, "_reconcile_resumable_terminal", seat)

    await _recover_once(
        world,
        monkeypatch,
        RecoveryObservation(landscape_status, False, _fanout_accounting() if accounting else None, sources_complete=True),
    )

    world.execution.recover_run.assert_awaited_once()
    assert world.execution.recover_run.await_args.kwargs == {"resume_existing": True}
    close.assert_not_awaited()
    seat.assert_not_called()
    abandon.assert_not_called()
    world.blobs.finalize_run_output_blobs.assert_not_awaited()
    row = world.row()
    assert (row.status, row.saga_state) == ("failed", "admission_refusal_pending")
    assert world.event_count() == 0


_BASE_ROUTE_CASES = [
    pytest.param("failed", "Run failed: sink unavailable", RunStatus.FAILED, "seat", id="failed-landscape-failed"),
    pytest.param("cancelled", None, RunStatus.INTERRUPTED, "seat", id="cancelled-landscape-interrupted"),
    # The round-2 F4 shape: no user cancel, Landscape still RUNNING mid-read with no live leader.
    pytest.param("failed", "Run failed: sink unavailable", RunStatus.RUNNING, "transfer", id="failed-landscape-mid-read"),
    pytest.param("cancelled", None, None, "transfer", id="cancelled-no-landscape"),
    pytest.param("completed", None, RunStatus.COMPLETED, "reconcile", id="completed-landscape-completed"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error", "landscape_status", "route"), _BASE_ROUTE_CASES)
async def test_sessions_terminal_rows_take_base_route(
    world_factory,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    error: str | None,
    landscape_status: RunStatus | None,
    route: str,
) -> None:
    """An owner-written terminal status with saga ``running`` keeps base's route, with no mid-read or drift step."""
    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(
        status=status,
        error=error,
        finished_at=datetime.now(UTC),
        landscape_run_id=None if landscape_status is None else str(world.run_id),
    )
    _admitted_input(world, monkeypatch)
    abandon = _forbid(world, monkeypatch)
    close = AsyncMock(spec=world.coordinator._close_projected_run)
    monkeypatch.setattr(world.coordinator, "_close_projected_run", close)
    seat = Mock(spec=world.coordinator._reconcile_resumable_terminal)
    monkeypatch.setattr(world.coordinator, "_reconcile_resumable_terminal", seat)
    world.execution.recover_run = AsyncMock(spec=ExecutionServiceImpl.recover_run, return_value=False)
    observation = (
        RecoveryObservation(None, False, None)
        if landscape_status is None
        else RecoveryObservation(
            landscape_status,
            False,
            None if landscape_status is RunStatus.RUNNING else _fanout_accounting(),
            # The mid-read settlement would apply to a non-terminal row.
            sources_complete=False,
        )
    )

    await _recover_once(world, monkeypatch, observation)

    abandon.assert_not_called()
    close.assert_not_awaited()
    if route == "seat":
        seat.assert_called_once()
        assert seat.call_args.args[1] is landscape_status
        world.execution.recover_run.assert_not_called()
    elif route == "transfer":
        seat.assert_not_called()
        world.execution.recover_run.assert_awaited_once()
        assert world.execution.recover_run.await_args.kwargs == {"resume_existing": landscape_status is not None}
    else:
        seat.assert_not_called()
        world.execution.recover_run.assert_not_called()
        assert world.row().saga_state == "terminal"
        assert world.event_count() == 1
    row = world.row()
    assert (row.status, row.error, row.cancellation_source, row.recovery_required_reason) == (status, error, None, None)


@pytest.mark.asyncio
async def test_sessions_landscape_contradiction_sets_the_run_aside_unchanged(world_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(status="failed", error="Run failed: sink unavailable", finished_at=datetime.now(UTC), landscape_run_id=str(world.run_id))
    _forbid(world, monkeypatch)

    as_found = world.row()
    set_aside = Mock(wraps=world.coordinator._set_aside)
    monkeypatch.setattr(world.coordinator, "_set_aside", set_aside)

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.COMPLETED, False, _fanout_accounting()))

    ((damage,), _) = set_aside.call_args
    assert set_aside.call_count == 1
    assert (type(damage), damage.run_id, damage.error_type) == (DamagedRunRecordError, str(world.run_id), "AuditIntegrityError")
    assert type(damage.__cause__) is AuditIntegrityError and "contradicts Landscape" in str(damage.__cause__)
    world.execution.set_damaged_runs.assert_called_once_with({str(world.run_id): "AuditIntegrityError"})
    row = world.row()
    assert row == as_found
    assert (row.status, row.saga_state) == ("failed", "running")
    world.blobs.finalize_run_output_blobs.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_run_stopped_in_order_is_ended_with_its_reason_when_this_build_cannot_continue_it(
    world_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its server stopped it to be continued, so a refusal is told to its user as it is for a run still running."""
    world = await world_factory(status="running", finalize_fails=False)
    _interrupted_landscape_run(world)
    _envelope_refusing_recover_run(world, EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED)

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=True))

    row = world.row()
    assert (row.status, row.saga_state, row.error, row.cancellation_source, row.recovery_required_reason) == (
        "cancelled",
        "terminal",
        BUILD_CHANGED_IMPLEMENTATION.told_with(rows_written=False).message,
        "reconciler",
        BUILD_CHANGED_IMPLEMENTATION.reason.value,
    )
    assert world.event_count() == 1
    world.execution.recover_run.assert_awaited_once()
    world.blobs.finalize_run_output_blobs.assert_awaited_once()
    assert world.blobs.finalize_run_output_blobs.await_args.kwargs["success"] is False


@pytest.mark.asyncio
async def test_a_run_its_user_cancelled_ends_as_cancelled_also_when_this_build_cannot_continue_it(
    world_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its server stopped it after the cancel was stored: the user asked for that end, so no reason and no "run it again" is told."""
    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
    _interrupted_landscape_run(world)
    _envelope_refusing_recover_run(world, EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED)

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=True))

    row = world.row()
    assert (row.status, row.saga_state, row.error, row.cancellation_source, row.recovery_required_reason) == (
        "cancelled",
        "terminal",
        None,
        "user",
        None,
    )
    assert stored_recovery_settlement(status=row.status, cancellation_source=row.cancellation_source) is None
    assert world.event_count() == 1
    world.execution.recover_run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("rows_written", [False, True])
async def test_an_abandoned_complete_run_ends_with_the_neutral_message_without_drift_check(
    world_factory, monkeypatch: pytest.MonkeyPatch, rows_written: bool
) -> None:
    """What the operator CLI's ``elspeth abandon`` leaves in Landscape is an end: the run is not continued, even with drift."""
    world = await world_factory(status="running", finalize_fails=False)
    _abandoned_landscape_run(world.landscape_url, str(world.run_id), later_leaderships=0)
    _envelope_refusing_recover_run(world, EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED)

    observation = RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=True, rows_written=rows_written)
    await _recover_once(world, monkeypatch, observation)

    row = world.row()
    message = ENDED_IN_AUDIT.told_with(rows_written=rows_written).message
    assert (row.status, row.saga_state, row.error, row.cancellation_source, row.recovery_required_reason) == (
        "cancelled",
        "terminal",
        message,
        "reconciler",
        "unknown",
    )
    assert stored_recovery_settlement(status=row.status, cancellation_source=row.cancellation_source) == "stopped_by_system"
    assert world.event_count() == 1
    world.execution.recover_run.assert_not_awaited()
    # What the run has written is kept, as its message says.
    world.blobs.finalize_run_output_blobs.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_materialized", [False, True], ids=["still-running", "cancel-materialized"])
async def test_user_cancel_on_an_active_run_replays_usage_then_closes(
    world_factory, monkeypatch: pytest.MonkeyPatch, cancel_materialized: bool
) -> None:
    """Base's order (rebind, usage replay, ``recover_run``), then the seat reconcile once Landscape shows the cancel."""
    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
    order: list[str] = []

    async def replay(*_args: object) -> None:
        order.append("replay")

    async def recover_run(*_args: object, **_kwargs: object) -> bool:
        order.append("recover_run")
        return False

    monkeypatch.setattr(
        world.coordinator, "_reconcile_token_usage", AsyncMock(spec=world.coordinator._reconcile_token_usage, side_effect=replay)
    )
    world.execution.recover_run = AsyncMock(spec=ExecutionServiceImpl.recover_run, side_effect=recover_run)
    seat = Mock(spec=world.coordinator._reconcile_resumable_terminal)
    monkeypatch.setattr(world.coordinator, "_reconcile_resumable_terminal", seat)
    then = (
        RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting())
        if cancel_materialized
        else RecoveryObservation(RunStatus.RUNNING, False, None)
    )

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.RUNNING, False, None), then=then)

    assert order == ["replay", "recover_run"]
    if cancel_materialized:
        seat.assert_called_once()
        assert seat.call_args.args[1] is RunStatus.INTERRUPTED
    else:
        seat.assert_not_called()


@pytest.mark.asyncio
async def test_drained_mid_read_run_settles_interrupted_mid_read(world_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    """An owner-interrupted run whose input was still being read settles with the mid-read message; its outputs are finalized."""
    world = await world_factory(status="running", finalize_fails=False)
    _interrupted_landscape_run(world)

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=False))

    row = world.row()
    assert (row.status, row.saga_state, row.error, row.cancellation_source, row.recovery_required_reason) == (
        "cancelled",
        "terminal",
        MID_READ.told_with(rows_written=False).message,
        "reconciler",
        "incomplete_source",
    )
    world.blobs.finalize_run_output_blobs.assert_awaited_once()
    assert world.blobs.finalize_run_output_blobs.await_args.kwargs["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exports_first", "later_leaderships", "preserved"),
    [
        pytest.param(0, _INTERRUPTION_LOOKUP_LEADERSHIPS - 1, True, id="abandon-within-lookup"),
        pytest.param(1, 1, True, id="abandon-behind-an-export"),
        pytest.param(0, _INTERRUPTION_LOOKUP_LEADERSHIPS, False, id="abandon-past-lookup"),
    ],
)
async def test_settled_reentry_keeps_outputs_only_when_its_abandon_is_found(
    world_factory, monkeypatch: pytest.MonkeyPatch, exports_first: int, later_leaderships: int, preserved: bool
) -> None:
    """Recovery's re-entry keeps the outputs of a run it took over; an abandon past the lookup takes base's finalize."""
    world = await world_factory(status="running", finalize_fails=False)
    _abandoned_landscape_run(world.landscape_url, str(world.run_id), later_leaderships=later_leaderships, exports_first=exports_first)
    world.set_row(
        status="cancelled",
        saga_state="running",
        finished_at=datetime.now(UTC),
        error=MID_READ.message,
        cancellation_source="reconciler",
        recovery_required_reason=MID_READ.reason.value,
    )

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=False))

    row = world.row()
    assert (row.status, row.saga_state, row.error, row.cancellation_source) == ("cancelled", "terminal", MID_READ.message, "reconciler")
    if preserved:
        world.blobs.finalize_run_output_blobs.assert_not_awaited()
    else:
        world.blobs.finalize_run_output_blobs.assert_awaited_once()
        assert world.blobs.finalize_run_output_blobs.await_args.kwargs["success"] is False


@pytest.mark.parametrize(("later_leaderships", "found", "rows_read"), [(3, True, 4), (300, False, _INTERRUPTION_LOOKUP_LEADERSHIPS)])
def test_interruption_lookup_reads_a_fixed_number_of_leaderships(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later_leaderships: int, found: bool, rows_read: int
) -> None:
    """The lookup reads at most ``_INTERRUPTION_LOOKUP_LEADERSHIPS`` rows however many passes have held the run."""
    import json

    from elspeth.core.landscape.database import LandscapeDB

    landscape_url = f"sqlite:///{tmp_path / 'l.db'}"
    _abandoned_landscape_run(landscape_url, "run-stuck", later_leaderships=later_leaderships)
    counting_json = Mock(wraps=json)
    monkeypatch.setattr(recovery_module, "json", counting_json)

    with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        assert (_interruption_entry_point(db, "run-stuck") == "abandon") is found

    assert counting_json.loads.call_count == rows_read


@pytest.mark.asyncio
async def test_unrepairable_completed_run_whose_finalize_raises_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the window, a completed run with no repairable event ends ``recovery_required`` with its text untouched."""
    from tests.unit.web.execution.test_recovery_close_projected_run import run_close_case

    engine = create_session_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    initialize_session_schema(engine)
    try:
        await run_close_case(
            engine,
            f"sqlite:///{tmp_path / 'l.db'}",
            monkeypatch,
            "completed",
            None,
            16,
            True,
            True,
            "recovery_required",
            None,
            0,
            "run_recovery_close_abandoned",
        )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_run_taken_over_in_the_same_pass_keeps_its_outputs(world_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    """A RUNNING mid-read run whose dead leader recovery takes over in this pass settles with its outputs left in place."""
    from elspeth.core.landscape.database import LandscapeDB
    from tests.fixtures.landscape import expire_leader_seat, make_factory

    world = await world_factory(status="running", finalize_fails=False)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        make_factory(db).run_lifecycle.begin_run({}, "v1", run_id=str(world.run_id))
        expire_leader_seat(db, str(world.run_id))

    await _recover_once(
        world,
        monkeypatch,
        RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=False),
        then=RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=False),
    )

    row = world.row()
    assert (row.status, row.saga_state, row.error, row.cancellation_source) == (
        "cancelled",
        "terminal",
        MID_READ.told_with(rows_written=False).message,
        "reconciler",
    )
    world.blobs.finalize_run_output_blobs.assert_not_awaited()


def _assert_displaced(db: LandscapeDB, pending: Path, owner: CoordinationToken) -> None:
    from elspeth.contracts.errors import RunLeadershipLostError
    from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
    from elspeth.core.payload_ledger.runtime import RunPayloadStore

    assert pending.read_bytes() == f"interrupted:{owner.run_id}".encode()
    binding = require_ready_payload_root(db, pending.parent.parent)
    with pytest.raises(RunLeadershipLostError):
        RunPayloadStore.resume(db, binding=binding, token=owner, policy=WEB_POLICY)


async def _recover_pending_writer(world_factory, execution_fixture: ExecutionTestCustody, tmp_path: Path, *, failed: bool) -> _World:
    """Recover after file verification and before registration."""
    from elspeth.contracts.run_start import RunStartPermitBinding
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.schema import RunSourceLifecycleState, payload_uses_table
    from tests.fixtures.landscape import expire_leader_seat, expire_worker, make_factory
    from tests.fixtures.run_payload_admission import begin_run_with_verified_file

    world = await _admitted_world(world_factory)
    run_id = str(world.run_id)
    world.set_row(landscape_run_id=run_id)
    permit = await world.sessions.assess_run_start_admission(world.run_id, session_operation_context=world.lease.context)
    assert permit.permit_id is not None and permit.permit_epoch is not None and permit.subject_hash is not None
    binding = RunStartPermitBinding(run_id, permit.permit_id, permit.permit_epoch, permit.subject_hash)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        owner, pending = begin_run_with_verified_file(
            db, factory, root=tmp_path / "payloads", permit=binding, source_state=RunSourceLifecycleState.LOADING
        )
        if failed:
            factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
            factory.run_coordination.release_seat(token=owner)
        else:
            expire_leader_seat(db, run_id)
            expire_worker(db.engine, owner.worker_id)
        assert pending.read_bytes() == f"interrupted:{run_id}".encode()
        uncommitted = select(payload_uses_table.c.digest).where(
            payload_uses_table.c.owner_id == run_id, payload_uses_table.c.digest == pending.name
        )
        with db.read_only_connection() as conn:
            assert conn.scalar(uncommitted) is None

    execution = _resume_worker(world, execution_fixture, tmp_path)
    coordinator = RunRecoveryCoordinator(world.sessions, execution, world.blobs, landscape_url=world.landscape_url, create_tables=False)
    observation = recovery_module.observe_run(world.landscape_url, run_id, create_tables=False)
    assert not observation.live_leader
    run = await world.sessions.get_run(world.run_id)
    if failed:
        assert observation.status is RunStatus.FAILED
        assert not recovery_module.should_settle_mid_read(observation)
        transferred = await coordinator._reconcile_or_transfer(run, observation, world.lease)
        assert not transferred
    else:
        assert observation.status is RunStatus.RUNNING
        assert recovery_module.should_settle_mid_read(observation)
        await coordinator._settle_recovery(run, observation, world.lease, MID_READ)

    with LandscapeDB.from_url(world.landscape_url, create_tables=False) as db:
        with db.read_only_connection() as conn:
            assert conn.scalar(uncommitted) is None
        _assert_displaced(db, pending, owner)
    final = recovery_module.observe_run(world.landscape_url, run_id, create_tables=False)
    assert final.status is (RunStatus.FAILED if failed else RunStatus.INTERRUPTED)
    assert not final.live_leader
    assert world.event_count() == 1
    return world


@pytest.mark.asyncio
async def test_mid_read_settlement_fences_displaced_writer(world_factory, execution_fixture: ExecutionTestCustody, tmp_path: Path) -> None:
    world = await _recover_pending_writer(world_factory, execution_fixture, tmp_path, failed=False)
    row = world.row()
    assert (row.status, row.saga_state, row.error, row.cancellation_source) == (
        "cancelled",
        "terminal",
        MID_READ.told_with(rows_written=False).message,
        "reconciler",
    )
    world.blobs.finalize_run_output_blobs.assert_not_awaited()


@pytest.mark.asyncio
async def test_terminal_reconciliation_fences_displaced_writer(
    world_factory, execution_fixture: ExecutionTestCustody, tmp_path: Path
) -> None:
    world = await _recover_pending_writer(world_factory, execution_fixture, tmp_path, failed=True)
    row = world.row()
    assert (row.status, row.saga_state, row.error) == ("failed", "terminal", "Recovered authoritative failed Landscape run")
    world.blobs.finalize_run_output_blobs.assert_awaited_once()
    assert world.blobs.finalize_run_output_blobs.await_args.kwargs["success"] is False


def test_a_run_taken_over_since_it_was_observed_is_not_one_its_owner_stopped(tmp_path: Path) -> None:
    """The newest leadership is then the one that runs it now, not the one that interrupted it."""
    from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
    from elspeth.core.landscape.database import LandscapeDB
    from tests.fixtures.landscape import leader_coordination_token, make_factory

    landscape_url = f"sqlite:///{tmp_path / 'l.db'}"

    def stopped_by_its_owner() -> bool:
        return recovery_module.interrupted_by_its_owner(landscape_url, "run-stopped", create_tables=False)

    with LandscapeDB.from_url(landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id="run-stopped")
        assert stopped_by_its_owner() is False
        owner = leader_coordination_token(factory, "run-stopped")
        factory.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=owner)
        factory.run_coordination.release_seat(token=owner)
        assert stopped_by_its_owner() is True

        taken_over = factory.run_coordination.acquire_run_leadership(
            run_id="run-stopped",
            worker_id=mint_worker_id("run-stopped"),
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            entry_point="resume",
        )
        assert stopped_by_its_owner() is False

        factory.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=taken_over)
        factory.run_coordination.release_seat(token=taken_over)
        assert stopped_by_its_owner() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("taken_over", [False, True])
async def test_a_resume_between_the_two_reads_of_a_pass_keeps_its_run(
    world_factory, monkeypatch: pytest.MonkeyPatch, taken_over: bool
) -> None:
    """The pass saw a run that its owner had stopped; before it asks who stopped it, another process resumes it."""
    from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
    from elspeth.core.landscape.database import LandscapeDB
    from tests.fixtures.landscape import make_factory

    world = await world_factory(status="running", finalize_fails=False)
    _admitted_input(world, monkeypatch)
    _interrupted_landscape_run(world)
    world.execution.recover_run.return_value = True
    before = world.row()
    if taken_over:
        with LandscapeDB.from_url(world.landscape_url, create_tables=False) as db:
            make_factory(db).run_coordination.acquire_run_leadership(
                run_id=str(world.run_id),
                worker_id=mint_worker_id(str(world.run_id)),
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                entry_point="resume",
            )

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=True))

    assert world.execution.recover_run.await_count == (0 if taken_over else 1)
    if taken_over:
        assert world.row() == before
        assert world.event_count() == 0


@pytest.mark.asyncio
async def test_a_settled_run_waits_when_the_audit_store_does_not_say_who_interrupted_it(
    world_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.web.execution.settlement import RunRecoveryDeferred

    world = await world_factory(status="running", finalize_fails=False)
    _abandoned_landscape_run(world.landscape_url, str(world.run_id), later_leaderships=0)
    world.set_row(
        status="cancelled",
        saga_state="running",
        finished_at=datetime.now(UTC),
        error=MID_READ.message,
        cancellation_source="reconciler",
        recovery_required_reason=MID_READ.reason.value,
    )
    with LandscapeDB.from_url(world.landscape_url, create_tables=False) as db:
        monkeypatch.setattr(world.coordinator, "_audit_engine", db.engine)
    holder = sqlite3.connect(world.landscape_url.removeprefix("sqlite:///"), isolation_level=None, check_same_thread=False)
    try:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        with pytest.raises(RunRecoveryDeferred):
            await _recover_once(
                world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=False)
            )
    finally:
        holder.close()

    assert world.row().saga_state == "running"
    world.blobs.finalize_run_output_blobs.assert_not_awaited()


def test_leadership_event_without_an_entry_point_is_an_integrity_failure(tmp_path: Path) -> None:
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.run_coordination_repository import record_coordination_event
    from tests.fixtures.landscape import make_factory

    landscape_url = f"sqlite:///{tmp_path / 'l.db'}"
    with LandscapeDB.from_url(landscape_url, create_tables=True) as db:
        make_factory(db).run_lifecycle.begin_run({}, "v1", run_id="run-corrupt")
        with db.engine.begin() as conn:
            record_coordination_event(
                conn,
                run_id="run-corrupt",
                event_type="leader_acquire",
                worker_id="worker:run-corrupt:damaged",
                leader_epoch=99,
                recorded_at=datetime.now(UTC),
                context={"role": "leader"},
            )
        with pytest.raises(AuditIntegrityError, match="leadership event context"):
            _interruption_entry_point(db, "run-corrupt")


def test_unparseable_leadership_event_context_is_an_integrity_failure(tmp_path: Path) -> None:
    from sqlalchemy import update as sql_update

    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.schema import run_coordination_events_table
    from tests.fixtures.landscape import make_factory

    landscape_url = f"sqlite:///{tmp_path / 'l.db'}"
    with LandscapeDB.from_url(landscape_url, create_tables=True) as db:
        make_factory(db).run_lifecycle.begin_run({}, "v1", run_id="run-corrupt")
        with db.engine.begin() as conn:
            conn.execute(
                sql_update(run_coordination_events_table)
                .where(
                    run_coordination_events_table.c.run_id == "run-corrupt",
                    run_coordination_events_table.c.event_type == "leader_acquire",
                )
                .values(context_json="{not json")
            )
        with pytest.raises(AuditIntegrityError, match="leadership event context"):
            _interruption_entry_point(db, "run-corrupt")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("history", "later_leaderships", "settlement"),
    [
        pytest.param("owner-drained", 0, MID_READ, id="owner-drained"),
        pytest.param("owner-drained", _INTERRUPTION_LOOKUP_LEADERSHIPS - 1, MID_READ, id="owner-drained-within-lookup"),
        pytest.param("owner-drained", _INTERRUPTION_LOOKUP_LEADERSHIPS, None, id="owner-drained-past-lookup"),
        pytest.param("operator-abandoned", 0, ENDED_IN_AUDIT, id="operator-abandoned"),
    ],
)
async def test_interrupted_mid_read_run_ends_as_its_interruption_shows(
    world_factory, monkeypatch: pytest.MonkeyPatch, history: str, later_leaderships: int, settlement: RecoverySettlement | None
) -> None:
    """An interrupted mid-read run says so only when Landscape positively shows its owner's interruption.

    ``operator-abandoned`` is what the operator CLI's ``elspeth abandon`` leaves
    on a run that died mid-read; that run ends with the neutral message. An
    interruption that the lookup does not find is a plain cancel.
    """
    world = await world_factory(status="running", finalize_fails=False)
    if history == "owner-drained":
        _interrupted_landscape_run(world, later_leaderships=later_leaderships)
    else:
        _abandoned_landscape_run(world.landscape_url, str(world.run_id), later_leaderships=later_leaderships)

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=False))

    row = world.row()
    outcome = (row.status, row.saga_state, row.error, row.cancellation_source, row.recovery_required_reason)
    stored = stored_recovery_settlement(status=row.status, cancellation_source=row.cancellation_source)
    if settlement is None:
        assert outcome == ("cancelled", "terminal", None, None, None)
        assert stored is None
    else:
        message = settlement.told_with(rows_written=False).message
        assert outcome == ("cancelled", "terminal", message, "reconciler", settlement.reason.value)
        assert stored == "stopped_by_system"
    assert world.event_count() == 1
    if settlement is ENDED_IN_AUDIT:
        # What the run has written is kept, as its message says.
        world.blobs.finalize_run_output_blobs.assert_not_awaited()
    else:
        world.blobs.finalize_run_output_blobs.assert_awaited_once()
        assert world.blobs.finalize_run_output_blobs.await_args.kwargs["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry_point", "settlement"),
    [
        pytest.param("prepared-restart", MID_READ, id="prepared-restart"),
        pytest.param("resume", MID_READ, id="resume"),
        pytest.param("cancel-prepared", None, id="cancel-prepared"),
        pytest.param("orphan-finalize", None, id="orphan-finalize"),
        pytest.param("web-durable-cancel", None, id="web-durable-cancel"),
        pytest.param("web-admission-refusal", None, id="web-admission-refusal"),
        pytest.param("abandon", ENDED_IN_AUDIT, id="abandon"),
    ],
)
async def test_interrupted_mid_read_run_ends_as_its_last_leadership_shows(
    world_factory, monkeypatch: pytest.MonkeyPatch, entry_point: str, settlement: RecoverySettlement | None
) -> None:
    """Only a leadership under which the owner executes the run shows its own interruption; an abandon ends with the neutral message, every other one with a plain cancel."""
    from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
    from elspeth.core.landscape.database import LandscapeDB
    from tests.fixtures.landscape import leader_token_for, make_factory

    world = await world_factory(status="running", finalize_fails=False)
    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id=run_id)
        factory.run_coordination.release_seat(token=leader_token_for(db, run_id))
        token = factory.run_coordination.acquire_run_leadership(
            run_id=run_id,
            worker_id=mint_worker_id(run_id),
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            entry_point=entry_point,
        )
        factory.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=token)
        factory.run_coordination.release_seat(token=token)

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=False))

    row = world.row()
    outcome = (row.status, row.saga_state, row.error, row.cancellation_source, row.recovery_required_reason)
    if settlement is None:
        assert outcome == ("cancelled", "terminal", None, None, None)
    else:
        message = settlement.told_with(rows_written=False).message
        assert outcome == ("cancelled", "terminal", message, "reconciler", settlement.reason.value)


@pytest.mark.asyncio
async def test_user_cancelled_close_over_an_abandoned_run_finalizes_outputs(world_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a run recovery settled keeps its outputs on close; a user-cancelled run over the same Landscape history finalizes them."""
    world = await world_factory(status="running", finalize_fails=False)
    _abandoned_landscape_run(world.landscape_url, str(world.run_id), later_leaderships=1)
    world.set_row(
        status="cancelled",
        saga_state="cancel_pending",
        finished_at=datetime.now(UTC),
        cancel_requested_at=datetime.now(UTC),
        cancellation_source="user",
    )

    await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.INTERRUPTED, False, _fanout_accounting(), sources_complete=False))

    row = world.row()
    assert (row.status, row.saga_state, row.cancellation_source) == ("cancelled", "terminal", "user")
    world.blobs.finalize_run_output_blobs.assert_awaited_once()
    assert world.blobs.finalize_run_output_blobs.await_args.kwargs["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["main-route", "engine-refusal"])
async def test_owner_failure_racing_a_drift_refusal_keeps_its_own_outcome(
    world_factory, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """An engine drift refusal never relabels a run its owner FAILED as a system update.

    The main route reconciles it to ``failed``. The engine-refusal hook defers
    and leaves Sessions unchanged for that route.
    """
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.web.config import WebSettings
    from tests.fixtures.landscape import leader_token_for, make_factory

    world = await world_factory(status="running", finalize_fails=False)
    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id=run_id)
        owner = leader_token_for(db, run_id)
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
        factory.run_coordination.release_seat(token=owner)

    if route == "main-route":
        await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.FAILED, False, _fanout_accounting(), sources_complete=True))
        row = world.row()
        assert (row.status, row.cancellation_source) == ("failed", None)
        return

    execution = execution_service_double()
    execution._session_service = world.sessions
    execution._blob_service = world.blobs
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_landscape_url.return_value = world.landscape_url
    execution._settings.landscape_passphrase = None

    # Real observe_run, coordinator and settlement writer behind the hook.
    settled = await ExecutionServiceImpl._settle_worker_recovery_refusal(
        execution, world.run_id, world.lease, ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED
    )

    assert settled is WorkerRecoveryRefusalResult.DEFER_TO_RECOVERY
    row = world.row()
    assert (row.status, row.error, row.cancellation_source, row.recovery_required_reason) == ("running", None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "landscape_status",
    [RunStatus.COMPLETED, RunStatus.EMPTY, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.FAILED, None],
    ids=["completed", "empty", "completed-with-failures", "failed", "landscape-missing"],
)
@pytest.mark.parametrize("refusal", ["engine", "precheck", "helper"])
async def test_engine_refusal_on_an_ended_run_defers_and_on_a_missing_run_declines(
    world_factory, landscape_status: RunStatus | None, refusal: str
) -> None:
    """The refusal hook settles only a run still running (or its owner's mid-read interruption).

    An ended run defers to recovery, whether or not the refusal carries an
    engine cause; a missing Landscape record declines. Through
    ``_mark_recovery_required_unless_settled`` (the envelope, late and
    recover_run refusals) an ended run gets no write and a missing record
    gets base's recovery-required write.
    """
    from structlog.testing import capture_logs

    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.web.config import WebSettings
    from elspeth.web.coordination.contracts import RecoveryRequiredReason
    from tests.fixtures.landscape import leader_token_for, make_factory

    world = await world_factory(status="running", finalize_fails=False)
    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        if landscape_status is not None:
            factory = make_factory(db)
            factory.run_lifecycle.begin_run({}, "v1", run_id=run_id)
            owner = leader_token_for(db, run_id)
            factory.run_lifecycle.complete_run(landscape_status, coordination_token=owner)
            factory.run_coordination.release_seat(token=owner)

    execution = execution_service_double()
    execution._session_service = world.sessions
    execution._blob_service = world.blobs
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_landscape_url.return_value = world.landscape_url
    execution._settings.landscape_passphrase = None

    async def decide(run_id: UUID, lease: SessionOperationLease, cause: ResumeRefusalCause | None) -> WorkerRecoveryRefusalResult:
        return await ExecutionServiceImpl._settle_worker_recovery_refusal(execution, run_id, lease, cause)

    execution._settle_worker_recovery_refusal = decide

    async def write(run_id: UUID, lease: SessionOperationLease, reason: RecoveryRequiredReason) -> bool:
        return await ExecutionServiceImpl._mark_recovery_required_unless_cancelled(execution, run_id, lease, reason)

    async def decide_again(
        run_id: UUID,
        lease: SessionOperationLease,
        cause: ResumeRefusalCause | None,
        refusal: ResumeRefusalCause | RecoveryRequiredReason,
    ) -> WorkerRecoveryRefusalResult:
        return await ExecutionServiceImpl._decide_again_after_a_late_cancel(execution, run_id, lease, cause, refusal)

    # The write and the retake are the real ones, so a write lands in the real session store.
    execution._mark_recovery_required_unless_cancelled = write
    execution._decide_again_after_a_late_cancel = decide_again

    with capture_logs() as logs:
        if refusal == "helper":
            settled = await ExecutionServiceImpl._mark_recovery_required_unless_settled(
                execution, world.run_id, world.lease, RecoveryRequiredReason.INCOMPLETE_SOURCE
            )
        else:
            cause = ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED if refusal == "engine" else None
            settled = await decide(world.run_id, world.lease, cause)

    assert settled is (WorkerRecoveryRefusalResult.DECLINED if landscape_status is None else WorkerRecoveryRefusalResult.DEFER_TO_RECOVERY)
    row = world.row()
    written = refusal == "helper" and landscape_status is None
    assert (row.status, row.error, row.cancellation_source) == ("running", None, None)
    assert (row.saga_state, row.recovery_required_reason) == (("recovery_required", "incomplete_source") if written else ("running", None))
    deferred = [entry["refusal_cause"] for entry in logs if entry["event"] == "run_worker_refusal_deferred_to_recovery"]
    assert deferred == (["incomplete_source"] if refusal == "helper" and landscape_status is not None else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("releases_seat", [True, False], ids=["failed-then-release", "failed-only"])
async def test_owner_failure_inside_the_abandon_window_stays_failed(
    world_factory, monkeypatch: pytest.MonkeyPatch, releases_seat: bool
) -> None:
    """An owner that fails between recovery's abandon preflight and its takeover keeps its own failure.

    The owner's seat has lapsed; it wakes, writes FAILED and (in the first case) releases its seat after the
    preflight saw the run running. The abandon is refused and nothing is settled. The next pass reconciles the
    run to ``failed``, never to a system-update message.
    """
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.engine.orchestrator import abandon as abandon_module
    from elspeth.web.config import WebSettings
    from tests.fixtures.landscape import expire_leader_seat, leader_token_for, make_factory

    world = await world_factory(status="running", finalize_fails=False)
    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        make_factory(db).run_lifecycle.begin_run({}, "v1", run_id=run_id)
        owner = leader_token_for(db, run_id)
        expire_leader_seat(db, run_id)

    real_inspect = abandon_module.inspect_leaderless_run
    seen: list[RunStatus] = []

    def inspect_then_owner_fails(db: LandscapeDB, rid: str) -> abandon_module.LeaderlessRunPreflight:
        preflight = real_inspect(db, rid)
        factory = make_factory(db)
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
        if releases_seat:
            factory.run_coordination.release_seat(token=owner)
        landscape_run = factory.run_lifecycle.get_run(rid)
        assert landscape_run is not None
        seen.append(landscape_run.status)
        return preflight

    monkeypatch.setattr(abandon_module, "inspect_leaderless_run", inspect_then_owner_fails)
    execution = execution_service_double()
    execution._session_service = world.sessions
    execution._blob_service = world.blobs
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_landscape_url.return_value = world.landscape_url
    execution._settings.landscape_passphrase = None

    await ExecutionServiceImpl._settle_worker_recovery_refusal(
        execution, world.run_id, world.lease, ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED
    )
    monkeypatch.setattr(abandon_module, "inspect_leaderless_run", real_inspect)

    assert seen == [RunStatus.FAILED]
    landscape = recovery_module.observe_run(world.landscape_url, run_id, create_tables=False)
    assert landscape.status == RunStatus.FAILED
    row = world.row()
    assert (row.status, row.error, row.cancellation_source, row.recovery_required_reason) == ("running", None, None, None)

    if releases_seat:
        await _recover_once(world, monkeypatch, landscape)
        row = world.row()
        assert (row.status, row.cancellation_source, row.recovery_required_reason) == ("failed", None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner_outcome", [None, RunStatus.FAILED, RunStatus.COMPLETED], ids=["still-running", "owner-failed", "owner-completed"]
)
@pytest.mark.parametrize("refusal", ["engine", "helper"])
async def test_engine_refusal_cancel_arm_finalizes_only_a_running_run(
    world_factory, monkeypatch: pytest.MonkeyPatch, owner_outcome: RunStatus | None, refusal: str, tmp_path: Path
) -> None:
    """A user cancel pending at a resume's refusal is materialized only on a run still running.

    The run's effects had begun (EXECUTING admission) and its seat is vacant. If
    the owner recorded its own outcome first, the cancel's takeover is refused:
    the run keeps its own outcome, the hook writes nothing and says so
    (DEFER_TO_RECOVERY), and the next pass reconciles by observation.

    A refusal with no engine cause (here through
    ``_mark_recovery_required_unless_settled``, with the real session
    authority) takes the same cancel arm and writes no recovery-required
    entry: the user's cancel beats it, so a still-running run ends cancelled.
    """
    from functools import partial

    from elspeth.contracts.run_start import RunStartPermitBinding
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
    from elspeth.core.landscape.schema import RunSourceLifecycleState, payload_uses_table
    from elspeth.web.config import WebSettings
    from elspeth.web.coordination.contracts import RecoveryRequiredReason, StartPermitState
    from elspeth.web.execution import service as service_module
    from elspeth.web.sessions.protocol import RunStartPermitRecord
    from tests.fixtures.landscape import make_factory
    from tests.fixtures.run_payload_admission import begin_run_with_verified_file

    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
    run_id = str(world.run_id)
    binding = RunStartPermitBinding(run_id, "permit-1", 1, "e" * 64)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        if owner_outcome is None:
            owner, pending = begin_run_with_verified_file(
                db, factory, root=tmp_path / "payloads", permit=binding, source_state=RunSourceLifecycleState.EXHAUSTED
            )
        else:
            from elspeth.core.payload_ledger.permit import stage_for_permit

            owner = promoted(stage_for_permit(db, root=tmp_path / "payloads", permit=binding, policy=WEB_POLICY), permit=binding)
            RunStartAdmissionRepository(db).mark_executing(binding, coordination_token=owner)
            factory.run_lifecycle.complete_run(owner_outcome, coordination_token=owner)
        factory.run_coordination.release_seat(token=owner)

    sessions = Mock(spec=SessionServiceImpl)
    sessions.get_run = world.sessions.get_run
    sessions.get_run_execution_input = AsyncMock(spec=SessionServiceImpl.get_run_execution_input, return_value=Mock(spec=RunExecutionInput))
    sessions.observe_run_start_permit_for_cleanup = AsyncMock(
        spec=SessionServiceImpl.observe_run_start_permit_for_cleanup,
        return_value=RunStartPermitRecord(
            run_id=run_id,
            state=StartPermitState.START_PERMITTED,
            permit_id=binding.permit_id,
            permit_epoch=binding.permit_epoch,
            subject_hash=binding.subject_hash,
            issued_at=datetime.now(UTC),
            cancelled_at=None,
        ),
    )
    # Only the PREPARED arm reads the cancelled envelope; the EXECUTING arm under test does not.
    monkeypatch.setattr(service_module, "read_cancelled_execution_envelope", Mock(spec=service_module.read_cancelled_execution_envelope))
    monkeypatch.setattr(
        service_module, "open_landscape_db", lambda _settings: LandscapeDB.from_url(world.landscape_url, create_tables=False)
    )
    execution = execution_service_double()
    execution._session_service = sessions
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_payload_store_path.return_value = tmp_path / "payloads"

    async def materialize(run: RunRecord, lease: SessionOperationLease, *, effects_may_have_begun: bool) -> None:
        await ExecutionServiceImpl._materialize_durable_cancellation(execution, run, lease, effects_may_have_begun=effects_may_have_begun)

    execution._materialize_durable_cancellation = materialize
    # A recovery-required write, were one made, lands in the real session store.
    sessions.session_operation_authority = world.sessions.session_operation_authority

    async def decide(run_id: UUID, lease: SessionOperationLease, cause: ResumeRefusalCause | None) -> WorkerRecoveryRefusalResult:
        return await ExecutionServiceImpl._settle_worker_recovery_refusal(execution, run_id, lease, cause)

    execution._settle_worker_recovery_refusal = decide

    async def write(run_id: UUID, lease: SessionOperationLease, reason: RecoveryRequiredReason) -> bool:
        return await ExecutionServiceImpl._mark_recovery_required_unless_cancelled(execution, run_id, lease, reason)

    async def decide_again(
        run_id: UUID,
        lease: SessionOperationLease,
        cause: ResumeRefusalCause | None,
        refusal: ResumeRefusalCause | RecoveryRequiredReason,
    ) -> WorkerRecoveryRefusalResult:
        return await ExecutionServiceImpl._decide_again_after_a_late_cancel(execution, run_id, lease, cause, refusal)

    # The write and the retake are the real ones, so a write lands in the real session store.
    execution._mark_recovery_required_unless_cancelled = write
    execution._decide_again_after_a_late_cancel = decide_again

    if refusal == "helper":
        settled = await ExecutionServiceImpl._mark_recovery_required_unless_settled(
            execution, world.run_id, world.lease, RecoveryRequiredReason.MISSING_BASELINE
        )
    else:
        settled = await decide(world.run_id, world.lease, ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED)

    assert settled is (WorkerRecoveryRefusalResult.SETTLED if owner_outcome is None else WorkerRecoveryRefusalResult.DEFER_TO_RECOVERY)
    landscape = recovery_module.observe_run(world.landscape_url, run_id, create_tables=False)
    assert landscape.status == (RunStatus.INTERRUPTED if owner_outcome is None else owner_outcome)
    row = world.row()
    assert (row.status, row.saga_state, row.recovery_required_reason) == ("running", "cancel_pending", None)

    if owner_outcome is None:
        # The next pass ends the run as the user's cancel, not recovery-required.
        world.execution.recovery_payload_binding.side_effect = partial(ExecutionServiceImpl.recovery_payload_binding, execution)
        await _recover_once(world, monkeypatch, landscape)
        with LandscapeDB.from_url(world.landscape_url, create_tables=False) as db:
            _assert_displaced(db, pending, owner)
            with db.read_only_connection() as conn:
                assert (
                    conn.scalar(
                        select(payload_uses_table.c.digest).where(
                            payload_uses_table.c.owner_id == run_id, payload_uses_table.c.digest == pending.name
                        )
                    )
                    is None
                )
        row = world.row()
        assert (row.status, row.saga_state, row.cancellation_source, row.recovery_required_reason) == (
            "cancelled",
            "terminal",
            "user",
            None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("number", [17, 1e17, None], ids=["ordinary", "integral-double", "damaged"])
async def test_prepared_cancel_checks_the_original_settings_hash(
    world_factory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, number: float | None
) -> None:
    from elspeth.contracts.hashing import canonical_json, stable_hash
    from elspeth.contracts.run_start import RunStartPermitBinding
    from elspeth.core.landscape.schema import runs_table as headers
    from elspeth.core.payload_ledger.permit import stage_for_permit
    from elspeth.web.config import WebSettings
    from elspeth.web.coordination.contracts import StartPermitState
    from elspeth.web.execution import service as service_module
    from elspeth.web.sessions.protocol import RunStartPermitRecord
    from tests.fixtures.landscape import make_factory

    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
    run_id = str(world.run_id)
    binding = RunStartPermitBinding(run_id, "permit-1", 1, "f" * 64)
    root = tmp_path / "payloads"
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        owner = promoted(stage_for_permit(db, root=root, permit=binding, policy=WEB_POLICY), permit=binding)
        make_factory(db).run_coordination.release_seat(token=owner)
        config = {"number": number}
        with db.engine.begin() as conn:
            conn.execute(
                update(headers)
                .where(headers.c.run_id == run_id)
                .values(settings_json=canonical_json(config) if number is not None else "{", config_hash=stable_hash(config))
            )

    execution = execution_service_double()
    execution._settings = Mock(spec=WebSettings)
    execution._settings.get_payload_store_path.return_value = root
    execution._session_service = Mock(spec=SessionServiceImpl)
    execution._session_service.get_run_execution_input.return_value = Mock(spec=RunExecutionInput)
    execution._session_service.observe_run_start_permit_for_cleanup.return_value = RunStartPermitRecord(
        run_id, StartPermitState.START_PERMITTED, binding.permit_id, binding.permit_epoch, binding.subject_hash, datetime.now(UTC), None
    )
    envelope = SimpleNamespace(
        user_id="user-1",
        auth_provider_type="local",
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
        web_plugin_policy_evidence=None,
    )
    monkeypatch.setattr(service_module, "read_cancelled_execution_envelope", lambda _: envelope)
    monkeypatch.setattr(service_module, "_web_payload_policy", lambda _: WEB_POLICY)
    monkeypatch.setattr(service_module, "open_landscape_db", lambda _: LandscapeDB.from_url(world.landscape_url, create_tables=False))
    with pytest.raises(ValueError) if number is None else nullcontext():
        await ExecutionServiceImpl._materialize_durable_cancellation(
            execution, await world.sessions.get_run(world.run_id), world.lease, effects_may_have_begun=False
        )
    with LandscapeDB.from_url(world.landscape_url, create_tables=False) as db:
        run = make_factory(db).run_lifecycle.get_run(run_id)
        assert run is not None and run.status is (RunStatus.RUNNING if number is None else RunStatus.INTERRUPTED)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_outcome", [None, RunStatus.FAILED], ids=["still-running", "owner-failed"])
async def test_pre_start_cancel_fails_closed_on_an_executing_admission(
    world_factory, monkeypatch: pytest.MonkeyPatch, owner_outcome: RunStatus | None, tmp_path: Path
) -> None:
    """The pipeline worker's pre-start cancels never take the ``web-durable-cancel`` seat.

    Those callers run before this process starts the pipeline, so an EXECUTING
    admission there contradicts the cancel's own record. It raises before any
    takeover and leaves Landscape exactly as found, instead of a refused
    takeover being recorded as a compatibility refusal of a run the user
    cancelled.
    """
    from elspeth.contracts.run_start import RunStartPermitBinding
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
    from elspeth.core.landscape.schema import run_coordination_table
    from elspeth.web.config import WebSettings
    from elspeth.web.coordination.contracts import StartPermitState
    from elspeth.web.execution import service as service_module
    from elspeth.web.sessions.protocol import RunStartPermitRecord
    from tests.fixtures.landscape import make_factory

    world = await world_factory(status="running", finalize_fails=False)
    world.set_row(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
    run_id = str(world.run_id)
    binding = RunStartPermitBinding(run_id, "permit-1", 1, "f" * 64)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        from elspeth.core.payload_ledger.permit import stage_for_permit

        owner = promoted(stage_for_permit(db, root=tmp_path / "payloads", permit=binding, policy=WEB_POLICY), permit=binding)
        RunStartAdmissionRepository(db).mark_executing(binding, coordination_token=owner)
        if owner_outcome is not None:
            factory.run_lifecycle.complete_run(owner_outcome, coordination_token=owner)
        factory.run_coordination.release_seat(token=owner)
        with db.engine.connect() as conn:
            seat_before = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).one()

    sessions = Mock(spec=SessionServiceImpl)
    sessions.get_run_execution_input = AsyncMock(spec=SessionServiceImpl.get_run_execution_input, return_value=Mock(spec=RunExecutionInput))
    sessions.observe_run_start_permit_for_cleanup = AsyncMock(
        spec=SessionServiceImpl.observe_run_start_permit_for_cleanup,
        return_value=RunStartPermitRecord(
            run_id=run_id,
            state=StartPermitState.START_PERMITTED,
            permit_id=binding.permit_id,
            permit_epoch=binding.permit_epoch,
            subject_hash=binding.subject_hash,
            issued_at=datetime.now(UTC),
            cancelled_at=None,
        ),
    )
    monkeypatch.setattr(service_module, "read_cancelled_execution_envelope", Mock(spec=service_module.read_cancelled_execution_envelope))
    monkeypatch.setattr(
        service_module, "open_landscape_db", lambda _settings: LandscapeDB.from_url(world.landscape_url, create_tables=False)
    )
    execution = execution_service_double()
    execution._session_service = sessions
    execution._settings = Mock(spec=WebSettings)

    with pytest.raises(AuditIntegrityError, match="effects already began"):
        await ExecutionServiceImpl._materialize_durable_cancellation(
            execution, await world.sessions.get_run(world.run_id), world.lease, effects_may_have_begun=False
        )

    landscape = recovery_module.observe_run(world.landscape_url, run_id, create_tables=False)
    assert landscape.status == (RunStatus.RUNNING if owner_outcome is None else owner_outcome)
    with LandscapeDB.from_url(world.landscape_url, create_tables=False) as db, db.engine.connect() as conn:
        assert conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).one() == seat_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sources_complete", "admission_prepared"),
    [
        # Admitted, and no effect begun: it has read nothing, so it is not an interrupted read.
        pytest.param(False, True, id="prepared"),
        pytest.param(True, False, id="sources-complete"),
    ],
)
@pytest.mark.parametrize(
    ("reason", "settlement"),
    [
        (EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED, BUILD_CHANGED_IMPLEMENTATION),
        (EnvelopeRecoveryReason.POLICY_CHANGED, POLICY_CHANGED),
        (EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE, None),
    ],
)
async def test_a_refused_envelope_ends_a_running_run_or_leaves_it_to_wait(
    world_factory,
    monkeypatch: pytest.MonkeyPatch,
    sources_complete: bool,
    admission_prepared: bool,
    reason: EnvelopeRecoveryReason,
    settlement: RecoverySettlement | None,
) -> None:
    """The cause decides for every running run that was not interrupted while it read its input."""
    world = await world_factory(status="running", finalize_fails=False)
    _admitted_input(world, monkeypatch)
    _envelope_refusing_recover_run(world, reason)
    settle = AsyncMock(spec=world.coordinator._settle_recovery)
    monkeypatch.setattr(world.coordinator, "_settle_recovery", settle)

    with nullcontext() if settlement is not None else pytest.raises(RunRecoveryDeferred) as deferred:
        await _recover_once(
            world,
            monkeypatch,
            RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=sources_complete, admission_prepared=admission_prepared),
        )

    if deferred is not None:
        assert deferred.value.cause is RecoveryDeferralCause.SECRET_UNAVAILABLE
    world.execution.recover_run.assert_awaited_once()
    assert world.execution.recover_run.await_args.kwargs["resume_existing"] is True
    assert [call.args[3] for call in settle.await_args_list] == ([] if settlement is None else [settlement])


_DECIDED = {"no-candidate-and-ended", "no-candidate-and-gone", "looked-at"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "logged"),
    [
        ("session-in-use", []),
        # Another cause holds the run now: the one it had has ended.
        ("pass-failed", ["run_recovery_no_longer_deferred"]),
        ("damaged", []),
        ("no-candidate-and-open", []),
        ("no-candidate-and-damaged", []),
        ("no-candidate-and-ended", ["run_recovery_no_longer_deferred"]),
        ("no-candidate-and-gone", ["run_recovery_no_longer_deferred"]),
        ("looked-at", ["run_recovery_no_longer_deferred"]),
    ],
)
async def test_only_a_pass_that_decides_a_waiting_run_ends_its_logged_wait(
    world_factory, monkeypatch: pytest.MonkeyPatch, case: str, logged: list[str]
) -> None:
    """The wait of a run for its credential is logged once, whatever keeps a pass from looking at it."""
    from structlog.testing import capture_logs

    from elspeth.web.coordination.repository import SessionOperationConflictError
    from elspeth.web.sessions.protocol import DamagedRunRecordError

    world = await world_factory(status="running", finalize_fails=False)
    run = await world.sessions.get_run(world.run_id)
    damage = DamagedRunRecordError(str(world.run_id), error_type="AuditIntegrityError")
    waits = RunOnHold(RecoveryDeferralCause.SECRET_UNAVAILABLE)
    world.coordinator._on_hold = {str(world.run_id): waits}
    monkeypatch.setattr(
        world.sessions,
        "list_recoverable_run_records",
        AsyncMock(
            spec=SessionServiceImpl.list_recoverable_run_records,
            return_value=() if case.startswith("no-candidate") else (damage,) if case == "damaged" else (run,),
        ),
    )
    read_again = {
        "no-candidate-and-ended": replace(run, status="cancelled", finished_at=run.started_at),
        "no-candidate-and-gone": None,
        "no-candidate-and-damaged": damage,
    }
    monkeypatch.setattr(
        world.sessions,
        "read_recoverable_run_record",
        AsyncMock(spec=SessionServiceImpl.read_recoverable_run_record, side_effect=[read_again.get(case, run)]),
    )
    if case == "looked-at":
        monkeypatch.setattr(world.coordinator, "_recover_candidate", AsyncMock(spec=world.coordinator._recover_candidate))
    else:
        failure = RuntimeError("the visit failed") if case == "pass-failed" else SessionOperationConflictError()
        world.execution.execution_lease_release_registry = Mock(spec=ExecutionLeaseReleaseRegistry)
        monkeypatch.setattr(SessionOperationLease, "acquire", AsyncMock(spec=SessionOperationLease.acquire, side_effect=failure))

    with capture_logs() as logs:
        await world.coordinator.recover()

    assert [entry["event"] for entry in logs if "deferred" in entry["event"]] == logged
    left = RunOnHold(RecoveryDeferralCause.VISIT_FAILED, error_type="RuntimeError") if case == "pass-failed" else waits
    assert world.coordinator._on_hold == ({str(world.run_id): left} if case not in _DECIDED else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", list(RecoveryDeferralCause))
async def test_a_run_on_hold_is_on_the_one_list_with_its_cause_until_a_pass_finishes_with_it(
    world_factory, monkeypatch: pytest.MonkeyPatch, cause: RecoveryDeferralCause
) -> None:
    """Every cause takes the same way: logged once when it begins, kept while it lasts, logged once when it is over."""
    from structlog.testing import capture_logs

    failed = cause is RecoveryDeferralCause.VISIT_FAILED
    failure = RuntimeError("the visit failed") if failed else RunRecoveryDeferred(cause)
    world = await world_factory(status="running", finalize_fails=False)
    run = await world.sessions.get_run(world.run_id)
    monkeypatch.setattr(
        world.sessions, "list_recoverable_run_records", AsyncMock(spec=SessionServiceImpl.list_recoverable_run_records, return_value=(run,))
    )
    visit = AsyncMock(spec=world.coordinator._recover_candidate, side_effect=[failure, failure, None])
    monkeypatch.setattr(world.coordinator, "_recover_candidate", visit)
    listed = []

    with capture_logs() as logs:
        for _ in range(3):
            await world.coordinator.recover()
            listed.append(dict(world.coordinator._on_hold))

    hold = RunOnHold(cause, error_type="RuntimeError" if failed else None)
    assert listed == [{str(world.run_id): hold}, {str(world.run_id): hold}, {}]
    assert [entry["event"] for entry in logs] == (
        ["run_recovery_candidate_failed", "run_recovery_candidate_no_longer_fails"]
        if failed
        else ["run_recovery_deferred", "run_recovery_no_longer_deferred"]
    )
    assert {entry["run_id"] for entry in logs} == {str(world.run_id)}


# Each cross-thread wait in the worker tests ends here, above the execution
# service's 60 s loop-bridge give-up, so a lost wake-up fails the test instead of
# holding it forever. It does not bound the execution fixture's teardown joins.
_WORKER_TEST_DEADLINE_SECONDS = 120


async def _admitted_world(world_factory) -> _World:
    """The real-store world with a real, already issued run permit, as a submitted resume worker finds it."""
    from elspeth.web.coordination.contracts import StartPermitState
    from tests.unit.web.coordination.test_durable_run_admission import _admission

    world = await world_factory(status="failed", finalize_fails=False)
    _authority, context, run, _envelope = _admission(world.engine)
    permit = await world.sessions.issue_run_start_permit(run.id, session_operation_context=context)
    assert permit.state is StartPermitState.START_PERMITTED
    with world.engine.begin() as conn:
        conn.execute(update(runs_table).where(runs_table.c.id == str(run.id)).values(status="running", saga_state="running"))
    world.run_id = run.id
    world.lease.context = context
    return world


def _resume_worker(world: _World, execution_fixture: ExecutionTestCustody, tmp_path: Path) -> ExecutionServiceImpl:
    """A real execution service on the world's real session store and Landscape."""
    from elspeth.web.execution.progress import ProgressBroadcaster
    from tests.unit.web.execution.test_service import _WebSettingsStub, _YamlGeneratorStub

    settings = _WebSettingsStub()
    settings.landscape_url = world.landscape_url
    settings.payload_store_path = tmp_path / "payloads"
    settings.data_dir = tmp_path
    return execution_fixture.bind(
        ExecutionServiceImpl.for_trained_operator(
            loop=asyncio.get_running_loop(),
            broadcaster=Mock(spec=ProgressBroadcaster),
            settings=settings,
            session_service=world.sessions,
            secret_service=scoped_secret_service_without_secrets(world.engine),
            yaml_generator=_YamlGeneratorStub(),
            telemetry=build_sessions_telemetry(),
            execution_lease_release_registry=execution_fixture.registry(asyncio.get_running_loop()),
            blob_service=world.blobs,
        )
    )


def _worker_envelope() -> SimpleNamespace:
    """These workers load YAML for the test owner and have no pinned secrets."""
    return SimpleNamespace(
        settings=None,
        secret_resolver=PinnedSecretResolver("alice", ()),
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
        web_plugin_policy_evidence=None,
    )


async def _run_refused_resume(execution: ExecutionServiceImpl, world: _World, refusal: BaseException) -> object:
    """Drive the real worker's resume; ``refusal`` is raised at its first Landscape read (the admission observe)."""
    import threading
    from unittest.mock import patch

    from tests.unit.web.execution.test_service import _TEST_PIPELINE_YAML

    with patch("elspeth.core.landscape.run_start_admission.RunStartAdmissionRepository.observe", side_effect=refusal) as observe:
        async with asyncio.timeout(_WORKER_TEST_DEADLINE_SECONDS):
            result = await asyncio.to_thread(
                execution._run_pipeline,
                str(world.run_id),
                _TEST_PIPELINE_YAML,
                threading.Event(),
                **_worker_args(world.lease),
                durable_admission=True,
                resume_existing=True,
                restored_envelope=_worker_envelope(),
            )
    observe.assert_called_once()
    return result


def _leaderless_checkpoint(world: _World, execution: ExecutionServiceImpl, tmp_path: Path) -> tuple[str, CoordinationToken]:
    """Leave an admissible checkpoint and return its former owner's identity."""

    from elspeth.config_loading import load_settings_from_yaml_string
    from elspeth.contracts import NodeType
    from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.schema import RunSourceLifecycleState
    from elspeth.web.execution.preflight import build_validated_runtime_graph
    from tests.fixtures.base_classes import create_observed_contract
    from tests.fixtures.landscape import leader_token_for, make_factory, register_test_node
    from tests.fixtures.run_payload_admission import active_run_payload
    from tests.helpers.checkpoint import create_checkpoint
    from tests.unit.web.execution.test_preflight_side_effects import _minimal_csv_pipeline_yaml

    run_id = str(world.run_id)
    world.set_row(landscape_run_id=run_id)
    world.blobs.run_output_write_admission.return_value = nullcontext()
    pipeline_yaml = _minimal_csv_pipeline_yaml(tmp_path)
    graph = build_validated_runtime_graph(
        load_settings_from_yaml_string(pipeline_yaml, expand_env_vars=False),
        plugin_snapshot=execution._plugin_snapshot_for_user(None, operation="execution"),
    ).graph
    (source_id,) = graph.get_sources()
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        store = active_run_payload(db, tmp_path / "payloads", run_id)
        factory = make_factory(db, payload_store=store)
        owner = leader_token_for(db, run_id)
        register_test_node(factory.data_flow, run_id, source_id, node_type=NodeType.SOURCE, plugin_name="csv")
        factory.run_lifecycle.record_run_source(
            source_node_id=source_id,
            source_name="primary",
            plugin_name="csv",
            config_hash="c" * 64,
            lifecycle_state=RunSourceLifecycleState.EXHAUSTED,
            source_schema_json='{"type":"object","properties":{"name":{"type":"string"}}}',
            schema_contract=create_observed_contract({"name": "Ada"}),
            coordination_token=owner,
        )
        manager = CheckpointManager(db)
        checkpoint = create_checkpoint(manager, run_id=run_id, sequence_number=1, graph=graph, coordination_token=owner)
        factory.run_coordination.release_seat(token=owner)
        point = RecoveryManager(db, manager).get_resume_point(run_id, graph)
        assert point.checkpoint.checkpoint_id == checkpoint.checkpoint_id
    return pipeline_yaml, owner


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["running", "cancel_pending", "terminal"])
async def test_resume_worker_losing_membership_leaves_the_owner_to_settle(
    world_factory, execution_fixture: ExecutionTestCustody, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A departed worker cannot close outputs or replace a peer's decision."""
    import threading
    from unittest.mock import patch

    from elspeth.contracts.errors import RunWorkerEvictedError
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.run_coordination_repository import fenced_member_transaction
    from elspeth.engine.orchestrator import Orchestrator

    world = await _admitted_world(world_factory)
    execution = _resume_worker(world, execution_fixture, tmp_path)
    pipeline_yaml, owner = _leaderless_checkpoint(world, execution, tmp_path)
    snapshots = []

    def lose_membership(*_args: object, **_kwargs: object) -> None:
        if state == "cancel_pending":
            world.set_row(saga_state=state, cancel_requested_at=datetime.now(UTC), cancellation_source="user")
        elif state == "terminal":
            world.set_row(saga_state=state, status="completed", finished_at=datetime.now(UTC))
        snapshots.append(world.row())
        if state == "terminal":
            raise RunWorkerEvictedError(worker_id=owner.worker_id, run_id=owner.run_id)
        with (
            LandscapeDB.from_url(world.landscape_url, create_tables=False) as db,
            fenced_member_transaction(db.engine, member_token=owner.membership, verb="claim_ready"),
        ):
            pytest.fail("The departed worker entered a fenced transaction")

    with patch.object(Orchestrator, "resume", autospec=True, side_effect=lose_membership) as resume:
        async with asyncio.timeout(_WORKER_TEST_DEADLINE_SECONDS):
            result = await asyncio.to_thread(
                execution._run_pipeline,
                str(world.run_id),
                pipeline_yaml,
                threading.Event(),
                **_worker_args(world.lease),
                durable_admission=True,
                resume_existing=True,
                restored_envelope=_worker_envelope(),
            )
    resume.assert_called_once()
    assert result is None
    assert snapshots == [world.row()]
    assert world.selected_by_discovery() is (state != "terminal")
    assert world.event_count() == 0
    world.blobs.finalize_run_output_blobs.assert_not_awaited()
    if state != "terminal":
        # Recovery leaves a live successor alone, then projects its success even after a late cancel.
        with monkeypatch.context() as live_pass:
            await _recover_once(world, live_pass, RecoveryObservation(RunStatus.RUNNING, True, None))
        assert snapshots == [world.row()]
        await _recover_once(world, monkeypatch, RecoveryObservation(RunStatus.COMPLETED, False, _fanout_accounting()))
        assert (world.row().status, world.row().saga_state) == ("completed", "terminal")
        assert world.event_count() == 1
        assert not world.selected_by_discovery()
        world.blobs.finalize_run_output_blobs.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["own", "foreign", "chained"])
async def test_fresh_web_run_defers_only_its_own_membership_loss(
    world_factory, execution_fixture: ExecutionTestCustody, tmp_path: Path, case: str
) -> None:
    """Run through the orchestrator, losing the current seat at the first source."""
    import threading
    from unittest.mock import patch

    from elspeth.contracts.errors import RunMembershipLostError
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.core.landscape.run_coordination_repository import fenced_member_transaction
    from elspeth.engine.orchestrator.source_iteration import SourceIterationDriver
    from tests.unit.web.execution.test_preflight_side_effects import _minimal_csv_pipeline_yaml

    world = await _admitted_world(world_factory)
    run_id = str(world.run_id)
    world.set_row(landscape_run_id=run_id)
    world.blobs.run_output_write_admission.return_value = nullcontext()
    execution = _resume_worker(world, execution_fixture, tmp_path)
    damage = AuditIntegrityError("inconsistent audit row")

    def lose_seat(
        _driver: SourceIterationDriver,
        _loop: object,
        factory: RecorderFactory,
        *_args: object,
        coordination_token: CoordinationToken,
        **_kwargs: object,
    ) -> None:
        assert coordination_token.run_id == run_id
        if case == "foreign":
            raise RunMembershipLostError(run_id="another-run", worker_id="peer", verb="claim_ready")
        factory.run_coordination.release_seat(token=coordination_token)
        if case == "chained":
            raise RunMembershipLostError(run_id=run_id, worker_id=coordination_token.worker_id, verb="claim_ready") from damage
        with fenced_member_transaction(factory._db.engine, member_token=coordination_token.membership, verb="claim_ready"):
            pytest.fail("The former owner entered a fenced transaction")

    with patch.object(SourceIterationDriver, "run_main_processing_loop", autospec=True, side_effect=lose_seat) as source:
        async with asyncio.timeout(_WORKER_TEST_DEADLINE_SECONDS):
            worker = asyncio.to_thread(
                execution._run_pipeline,
                run_id,
                _minimal_csv_pipeline_yaml(tmp_path),
                threading.Event(),
                **_worker_args(world.lease),
                durable_admission=True,
                restored_envelope=_worker_envelope(),
            )
            if case == "foreign":
                with pytest.raises(RunMembershipLostError, match="another-run"):
                    await worker
            elif case == "chained":
                with pytest.raises(AuditIntegrityError) as raised:
                    await worker
                assert raised.value is damage
                assert damage.__context__ is None
            else:
                assert await worker is None
    source.assert_called_once()
    if case == "foreign":
        assert world.row().status == "failed"
        world.blobs.finalize_run_output_blobs.assert_awaited_once()
    else:
        assert (world.row().status, world.row().saga_state) == ("running", "running")
        assert world.selected_by_discovery()
        world.blobs.finalize_run_output_blobs.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_worker_settles_changed_engine_version_as_implementation_drift(
    world_factory, execution_fixture: ExecutionTestCustody, tmp_path: Path
) -> None:
    """A leaderless run with a complete source reaches engine admission and settles through the worker."""
    import threading
    from unittest.mock import patch

    from elspeth.core.checkpoint import RecoveryManager
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.web.coordination.contracts import RecoveryRequiredReason
    from tests.helpers.checkpoint import change_recorded_engine_version

    world = await _admitted_world(world_factory)
    execution = _resume_worker(world, execution_fixture, tmp_path)
    pipeline_yaml, _owner = _leaderless_checkpoint(world, execution, tmp_path)
    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=False) as db:
        change_recorded_engine_version(db, run_id)

    with patch.object(RecoveryManager, "get_resume_point", autospec=True, side_effect=RecoveryManager.get_resume_point) as get_point:
        async with asyncio.timeout(_WORKER_TEST_DEADLINE_SECONDS):
            result = await asyncio.to_thread(
                execution._run_pipeline,
                run_id,
                pipeline_yaml,
                threading.Event(),
                **_worker_args(world.lease),
                durable_admission=True,
                resume_existing=True,
                restored_envelope=_worker_envelope(),
            )
    assert result is None
    get_point.assert_called_once()
    row = world.row()
    assert (row.status, row.saga_state, row.cancellation_source) == ("cancelled", "terminal", "reconciler")
    assert row.recovery_required_reason == RecoveryRequiredReason.IMPLEMENTATION_DRIFT.value
    assert row.error == BUILD_CHANGED_IMPLEMENTATION.told_with(rows_written=False).message
    assert recovery_module.observe_run(world.landscape_url, run_id, create_tables=False).status is RunStatus.INTERRUPTED


@pytest.mark.asyncio
async def test_a_run_whose_saved_progress_is_gone_ends_with_its_message(
    world_factory, execution_fixture: ExecutionTestCustody, tmp_path: Path
) -> None:
    """The real worker finds no checkpoint, and the run ends instead of staying recovery-required."""
    import threading

    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.schema import checkpoints_table

    world = await _admitted_world(world_factory)
    execution = _resume_worker(world, execution_fixture, tmp_path)
    pipeline_yaml, _owner = _leaderless_checkpoint(world, execution, tmp_path)
    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=False) as db, db.engine.begin() as conn:
        assert conn.execute(delete(checkpoints_table).where(checkpoints_table.c.run_id == run_id)).rowcount == 1

    async with asyncio.timeout(_WORKER_TEST_DEADLINE_SECONDS):
        result = await asyncio.to_thread(
            execution._run_pipeline,
            run_id,
            pipeline_yaml,
            threading.Event(),
            **_worker_args(world.lease),
            durable_admission=True,
            resume_existing=True,
            restored_envelope=_worker_envelope(),
        )

    assert result is None
    row = world.row()
    assert (row.status, row.saga_state, row.error, row.cancellation_source, row.recovery_required_reason) == (
        "cancelled",
        "terminal",
        PROGRESS_UNUSABLE.told_with(rows_written=False).message,
        "reconciler",
        PROGRESS_UNUSABLE.reason.value,
    )
    assert recovery_module.observe_run(world.landscape_url, run_id, create_tables=False).status is RunStatus.INTERRUPTED


@pytest.mark.asyncio
async def test_engine_release_refusal_marks_recovery_required_when_settlement_declines(
    world_factory, execution_fixture: ExecutionTestCustody, tmp_path: Path
) -> None:
    """The worker retains the upgrade reason when no terminal settlement takes ownership."""
    from elspeth.contracts.hashing import CANONICAL_VERSION, canonical_json, canonical_json_loads
    from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
    from elspeth.core.checkpoint.recovery import NonResumableRunError
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.schema import runs_table as landscape_runs
    from elspeth.web.coordination.contracts import RecoveryRequiredReason
    from tests.fixtures.landscape import leader_token_for, make_factory

    world = await _admitted_world(world_factory)
    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, CANONICAL_VERSION, run_id=run_id)
        factory.run_coordination.release_seat(token=leader_token_for(db, run_id))
        manifest = canonical_json_loads(factory.run_lifecycle.get_runtime_val_manifest(run_id))
        manifest["engine_version"] = "0.0.1"
        with db.engine.begin() as conn:
            conn.execute(
                update(landscape_runs).where(landscape_runs.c.run_id == run_id).values(runtime_val_manifest_json=canonical_json(manifest))
            )
        with pytest.raises(NonResumableRunError) as exc_info:
            RecoveryManager(db, CheckpointManager(db)).get_resume_point(run_id, ExecutionGraph())

    execution = _resume_worker(world, execution_fixture, tmp_path)
    execution._settle_worker_recovery_refusal = AsyncMock(
        spec=execution._settle_worker_recovery_refusal, return_value=WorkerRecoveryRefusalResult.DECLINED
    )
    assert await _run_refused_resume(execution, world, exc_info.value) is None
    row = world.row()
    assert (row.status, row.saga_state, row.recovery_required_reason) == (
        "running",
        "recovery_required",
        RecoveryRequiredReason.IMPLEMENTATION_DRIFT.value,
    )
    assert exc_info.value.cause is ResumeRefusalCause.ENGINE_VERSION_CHANGED


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["engine", "envelope", "late"])
async def test_each_worker_refusal_arm_takes_the_refusal_decision(
    world_factory,
    execution_fixture: ExecutionTestCustody,
    tmp_path: Path,
    arm: str,
) -> None:
    """Every refusal arm of the real worker's resume reaches the one refusal decision.

    The seam: each refusal is raised at the worker's first Landscape read, so
    this proves the worker's routing, not where a real resume first refuses
    (tests/integration/web/test_resume_worker_on_an_ended_run.py does that).

    - engine: an engine refusal (with its cause) on a run still running settles
      as an engine that cannot continue, keeping its outputs.
    - envelope / late: a resume's envelope refusal, or its late incomplete-source
      refusal, on a run whose Landscape record has ended writes nothing and
      leaves the run to the recovery pass.
    """
    from structlog.testing import capture_logs

    from elspeth.contracts.errors import IncompleteSourceResumeError
    from elspeth.core.checkpoint.recovery import NonResumableRunError
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.web.execution.settlement import ENGINE_CANNOT_CONTINUE
    from tests.fixtures.landscape import leader_token_for, make_factory

    world = await _admitted_world(world_factory)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id=str(world.run_id))
        owner = leader_token_for(db, str(world.run_id))
        if arm != "engine":
            factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=owner)
        factory.run_coordination.release_seat(token=owner)
    execution = _resume_worker(world, execution_fixture, tmp_path)
    refusal: BaseException = {
        "engine": NonResumableRunError(str(world.run_id), "implementation changed", cause=ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED),
        "envelope": ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE),
        "late": IncompleteSourceResumeError(str(world.run_id), {"source": "loading"}),
    }[arm]
    row_before = world.row()

    with capture_logs() as logs:
        assert await _run_refused_resume(execution, world, refusal) is None

    row = world.row()
    deferred = [entry["refusal_cause"] for entry in logs if entry["event"] == "run_worker_refusal_deferred_to_recovery"]
    if arm == "engine":
        assert (row.status, row.saga_state, row.error, row.cancellation_source) == (
            "cancelled",
            "terminal",
            ENGINE_CANNOT_CONTINUE.told_with(rows_written=False).message,
            "reconciler",
        )
        assert deferred == []
    else:
        assert row == row_before
        assert (row.status, row.saga_state, row.recovery_required_reason) == ("running", "running", None)
        assert deferred == ["incomplete_source"]
    # The worker's own abandon (engine arm) keeps the run's outputs; the deferrals touch none.
    world.blobs.finalize_run_output_blobs.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cause", "settlement"),
    [
        (ResumeRefusalCause.RATE_LIMIT_POLICY_CHANGED, RATE_LIMITS_CHANGED),
        (ResumeRefusalCause.CHECKPOINT_FORMAT_MISSING, PROGRESS_UNUSABLE),
        (ResumeRefusalCause.GROUP_UNSATISFIABLE, PROGRESS_UNUSABLE),
    ],
)
async def test_an_engine_refusal_ends_the_run_or_holds_it_for_its_user(
    world_factory,
    execution_fixture: ExecutionTestCustody,
    tmp_path: Path,
    cause: ResumeRefusalCause,
    settlement: RecoverySettlement | None,
) -> None:
    """A run still running that the engine refuses is ended with its own message, in both stores.

    An effect outside that may have happened is the exception: that run is held for its user.
    """
    from elspeth.core.checkpoint.recovery import NonResumableRunError
    from elspeth.core.landscape.database import LandscapeDB
    from tests.fixtures.landscape import leader_token_for, make_factory

    world = await _admitted_world(world_factory)
    run_id = str(world.run_id)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id=run_id)
        factory.run_coordination.release_seat(token=leader_token_for(db, run_id))
    execution = _resume_worker(world, execution_fixture, tmp_path)

    assert await _run_refused_resume(execution, world, NonResumableRunError(run_id, "refused", cause=cause)) is None

    row = world.row()
    landscape = recovery_module.observe_run(world.landscape_url, run_id, create_tables=False).status
    if settlement is None:
        assert (row.status, row.saga_state, row.error, landscape) == ("running", "recovery_required", None, RunStatus.RUNNING)
    else:
        assert (row.status, row.saga_state, row.error, row.cancellation_source, row.recovery_required_reason, landscape) == (
            "cancelled",
            "terminal",
            settlement.told_with(rows_written=False).message,
            "reconciler",
            settlement.reason.value,
            RunStatus.INTERRUPTED,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no-cancel", "cancel-after-the-decision", "cancel-then-envelope-refused"])
async def test_the_worker_recovery_required_write_yields_to_a_user_cancel_after_the_decision(
    world_factory,
    execution_fixture: ExecutionTestCustody,
    tmp_path: Path,
    case: str,
) -> None:
    """The worker's own recovery-required write never overwrites a user cancel that lands after its decision.

    The seam: the precheck refusal (incomplete source) is raised at the
    worker's first Landscape read, on a run still running in Landscape with no
    live leader. The decision and the cancel are the real ones; the cancel is
    committed through the real session store after the decision returns and
    before the write.

    - no-cancel: base's recovery-required write lands (the control).
    - cancel-after-the-decision: the write yields, the decision is taken once
      more, sees the cancel and settles it; nothing is marked recovery-required.
    - cancel-then-envelope-refused: the write yields, and the retake's cancel
      arm meets a refused envelope; that refusal is recorded as damage
      (recovery-required beside the recorded cancel), as at the decision's
      other callers.

    The cancel arm's Landscape materialization is recorded, not driven: this
    world's stored envelope is a fixture stub that the cancelled-envelope
    reader refuses. The PostgreSQL handoff test drives it for the helper's
    write.
    """
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.web.coordination.contracts import RecoveryRequiredReason
    from elspeth.web.execution.service import _RunRecoveryRequired
    from tests.fixtures.landscape import leader_token_for, make_factory

    world = await _admitted_world(world_factory)
    with LandscapeDB.from_url(world.landscape_url, create_tables=True) as db:
        factory = make_factory(db)
        factory.run_lifecycle.begin_run({}, "v1", run_id=str(world.run_id))
        factory.run_coordination.release_seat(token=leader_token_for(db, str(world.run_id)))
    execution = _resume_worker(world, execution_fixture, tmp_path)
    decide = execution._settle_worker_recovery_refusal
    decisions: list[str] = []

    async def decide_then_cancel(
        run_id: UUID, lease: SessionOperationLease, cause: ResumeRefusalCause | None
    ) -> WorkerRecoveryRefusalResult:
        decided = await decide(run_id, lease, cause)
        decisions.append(decided.name)
        if case != "no-cancel" and len(decisions) == 1:
            await world.sessions.request_run_cancellation(
                run_id, session_id=UUID(world.row().session_id), user_id="alice", auth_provider_type="local"
            )
        return decided

    materialized: list[tuple[UUID, bool]] = []

    async def record_materialization(run: RunRecord, lease: SessionOperationLease, *, effects_may_have_begun: bool) -> None:
        materialized.append((run.id, effects_may_have_begun))
        if case == "cancel-then-envelope-refused":
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)

    execution._settle_worker_recovery_refusal = decide_then_cancel
    execution._materialize_durable_cancellation = record_materialization
    assert await _run_refused_resume(execution, world, _RunRecoveryRequired(RecoveryRequiredReason.INCOMPLETE_SOURCE)) is None

    row = world.row()
    if case == "no-cancel":
        assert decisions == ["DECLINED"], decisions
        assert materialized == []
        assert (row.status, row.saga_state, row.recovery_required_reason) == ("running", "recovery_required", "incomplete_source")
        return
    assert row.cancel_requested_at is not None
    assert materialized == [(world.run_id, True)]
    if case == "cancel-after-the-decision":
        # Retaken exactly once; the retake took the cancel arm.
        assert decisions == ["DECLINED", "SETTLED"], decisions
        assert (row.status, row.saga_state, row.recovery_required_reason, row.cancellation_source) == (
            "running",
            "cancel_pending",
            None,
            "user",
        )
    else:
        # The retake's decision raised the envelope refusal instead of returning.
        assert decisions == ["DECLINED"], decisions
        assert (row.status, row.saga_state, row.recovery_required_reason, row.cancellation_source) == (
            "running",
            "recovery_required",
            "compatibility_mismatch",
            "user",
        )


@pytest.mark.asyncio
async def test_a_yielded_recovery_required_write_is_retaken_at_most_once() -> None:
    """The helper's retake after a yielded write is bounded by construction, not by what the retake decides.

    Adverse case: every decision declines and every guarded write yields. The
    helper decides, writes once, retakes once and returns the retake's
    DECLINED; it never writes or decides a third time.
    """
    from elspeth.web.coordination.contracts import RecoveryRequiredReason

    execution = execution_service_double()
    run_id = uuid4()
    lease = Mock(spec=SessionOperationLease)
    calls: list[str] = []

    async def decide(_run_id: UUID, _lease: SessionOperationLease, cause: ResumeRefusalCause | None) -> WorkerRecoveryRefusalResult:
        calls.append("decide")
        if len(calls) > 6:
            raise AssertionError(f"unbounded retake: {calls}")
        return WorkerRecoveryRefusalResult.DECLINED

    async def guarded_write(_run_id: UUID, _lease: SessionOperationLease, reason: RecoveryRequiredReason) -> bool:
        calls.append("write")
        return False

    async def decide_again(
        _run_id: UUID, _lease: SessionOperationLease, cause: ResumeRefusalCause | None, refusal: object
    ) -> WorkerRecoveryRefusalResult:
        return await ExecutionServiceImpl._decide_again_after_a_late_cancel(execution, _run_id, _lease, cause, refusal)

    async def helper(_run_id: UUID, _lease: SessionOperationLease, reason: RecoveryRequiredReason) -> WorkerRecoveryRefusalResult:
        return await ExecutionServiceImpl._mark_recovery_required_unless_settled(execution, _run_id, _lease, reason)

    execution._settle_worker_recovery_refusal = decide
    execution._mark_recovery_required_unless_cancelled = guarded_write
    execution._decide_again_after_a_late_cancel = decide_again
    execution._mark_recovery_required_unless_settled = helper

    result = await helper(run_id, lease, RecoveryRequiredReason.MISSING_BASELINE)

    assert result is WorkerRecoveryRefusalResult.DECLINED
    assert calls == ["decide", "write", "decide"]


@pytest.mark.asyncio
async def test_the_guarded_recovery_required_write_refuses_a_terminal_cancelled_run(world_factory) -> None:
    """Only an active run with a durable cancel makes the guarded write yield; a terminal row still raises."""
    from elspeth.web.coordination.contracts import RecoveryRequiredReason
    from elspeth.web.coordination.repository import SessionDerivedCustodyError

    world = await _admitted_world(world_factory)
    ended = datetime.now(UTC)
    world.set_row(status="cancelled", saga_state="terminal", cancel_requested_at=ended, cancellation_source="user", finished_at=ended)

    with pytest.raises(SessionDerivedCustodyError):
        world.sessions.session_operation_authority.mutate(
            world.lease.context,
            lambda tx: tx.runs.mark_recovery_required_unless_cancelled(run_id=world.run_id, reason=RecoveryRequiredReason.MISSING_BASELINE),
        )
    row = world.row()
    assert (row.status, row.saga_state, row.recovery_required_reason) == ("cancelled", "terminal", None)
