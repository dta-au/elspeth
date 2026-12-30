"""A run whose audit store gives no answer is left for the next recovery pass.

Every failure here is the driver's own: a SQLite file that another connection
holds exclusively, a PostgreSQL address where nothing listens, a file that is
not a database. None is constructed by hand.
"""

from __future__ import annotations

import asyncio
import socket
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, create_autospec
from uuid import UUID

import pytest
import structlog
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.exc import DatabaseError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from structlog.testing import capture_logs

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.landscape._database_ops import ReadOnlyDatabaseOps
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.unanswered import store_unanswered_reason
from elspeth.web import app as app_module
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.contracts import RecoveryRequiredReason, RunSagaState
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution import recovery
from elspeth.web.execution.recovery import RecoveryObservation, RunRecoveryCoordinator
from elspeth.web.execution.recovery_requests import EarlyRecoveryPasses
from elspeth.web.execution.service import WorkerRecoveryRefusalResult
from elspeth.web.landscape_access import audit_store_did_not_answer
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import run_events_table, sessions_table
from elspeth.web.sessions.protocol import DamagedRunRecordError, RunRecord
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.session_fences import seed_live_operation_context
from tests.helpers.session_store_errors import sqlite_engine
from tests.helpers.sqlite_driver_errors import sqlite_driver_error
from tests.helpers.start_permits import store_issued_permit
from tests.unit.web.blobs.test_service import _seed_active_run
from tests.unit.web.blobs.test_service_fencing import _insert_session
from tests.unit.web.execution.test_session_operation_lease import _execution_service

execution_fixture = execution_custody.execution_fixture


def _sessions(tmp_path: Path) -> tuple[Engine, SessionServiceImpl]:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    return engine, SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))


async def _running_run_without_baseline(engine: Engine, sessions: SessionServiceImpl) -> RunRecord:
    """A running run that recovery can take. It has no execution input, so a visit marks it MISSING_BASELINE."""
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
    with engine.begin() as connection:
        store_issued_permit(connection, str(run_id))
    execute = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.EXECUTE)
    await sessions.update_run_status(run_id, "running", session_operation_context=execute)
    sessions.session_operation_authority.release(execute)
    return await sessions.get_run(run_id)


def _sqlite_audit_store(tmp_path: Path) -> tuple[Path, str, Engine]:
    """A healthy SQLite audit store and an engine of it, with no connection left open."""
    path = tmp_path / "landscape.db"
    url = f"sqlite:///{path}"
    with LandscapeDB.from_url(url) as db:
        engine = db.engine
    return path, url, engine


@contextmanager
def _held_exclusively(path: Path) -> Iterator[None]:
    """Another connection holds the whole SQLite file, so a reader gets no answer within its busy wait."""
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        yield
    finally:
        holder.close()


def _postgres_url_where_nothing_listens() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"postgresql+psycopg://elspeth@127.0.0.1:{port}/landscape"


def _order_candidates(monkeypatch: pytest.MonkeyPatch, sessions: SessionServiceImpl, order: list[RunRecord]) -> list[set[UUID]]:
    """Present the real candidates in ``order``; returns the set each pass discovered."""
    discover = sessions.list_recoverable_run_records
    discovered: list[set[UUID]] = []

    async def discover_in_order() -> tuple[RunRecord, ...]:
        candidates = {run.id: run for run in await discover()}
        discovered.append(set(candidates))
        return tuple(candidates[run.id] for run in order if run.id in candidates)

    monkeypatch.setattr(sessions, "list_recoverable_run_records", discover_in_order)
    return discovered


def _run_events(engine: Engine, run_id: UUID) -> list[str]:
    with engine.connect() as connection:
        return list(connection.execute(select(run_events_table.c.event_type).where(run_events_table.c.run_id == str(run_id))).scalars())


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["observe_run", "interrupted_by_its_owner"])
async def test_unanswered_audit_store_leaves_that_run_for_the_next_pass_and_the_pass_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody, question: str
) -> None:
    """One run's unanswered audit store does not end the pass; the next run is handled.

    A pass asks who interrupted a run only when it has seen that run as interrupted.
    """
    engine, sessions = _sessions(tmp_path)
    unanswered = await _running_run_without_baseline(engine, sessions)
    answered = await _running_run_without_baseline(engine, sessions)
    discovered = _order_candidates(monkeypatch, sessions, [unanswered, answered])
    landscape_path, landscape_url, audit_engine = _sqlite_audit_store(tmp_path)

    observe = recovery.observe_run
    ask = {"observe_run": observe, "interrupted_by_its_owner": recovery.interrupted_by_its_owner}[question]
    hold_first = {"on": True}
    held: list[str] = []

    def see_the_first_run_as_interrupted(url, run_id, **options):
        if run_id == str(unanswered.id) and hold_first["on"]:
            return RecoveryObservation(RunStatus.INTERRUPTED, False, None, sources_complete=True)
        return observe(url, run_id, **options)

    def ask_while_the_store_is_held_for_the_first_run(url, run_id, **options):
        if run_id == str(unanswered.id) and hold_first["on"]:
            held.append(run_id)
            with _held_exclusively(landscape_path):
                return ask(url, run_id, **options)
        return ask(url, run_id, **options)

    monkeypatch.setattr(recovery, "observe_run", see_the_first_run_as_interrupted)
    monkeypatch.setattr(recovery, question, ask_while_the_store_is_held_for_the_first_run)
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    coordinator = RunRecoveryCoordinator(
        sessions,
        execution,
        BlobServiceImpl(engine, tmp_path),
        landscape_url=landscape_url,
        create_tables=False,
        audit_engine=audit_engine,
    )
    try:
        with capture_logs() as logs:
            await coordinator.recover()

        assert held == [str(unanswered.id)]
        # The pass went on to the next run and decided it.
        decided = await sessions.get_run(answered.id)
        assert decided.saga_state is RunSagaState.RECOVERY_REQUIRED
        assert decided.recovery_required_reason is RecoveryRequiredReason.MISSING_BASELINE
        # Nothing lasting was recorded for the run that got no answer.
        left = await sessions.get_run(unanswered.id)
        assert (left.status, left.saga_state, left.recovery_required_reason, left.error) == (
            unanswered.status,
            unanswered.saga_state,
            None,
            None,
        )
        assert left.status == "running"
        assert _run_events(engine, unanswered.id) == []
        deferred = [entry for entry in logs if entry["event"] == "run_recovery_deferred"]
        assert [(entry["run_id"], entry["cause"]) for entry in deferred] == [(str(unanswered.id), "audit_store_unanswered")]
        assert not [entry for entry in logs if entry["event"] == "run_recovery_candidate_failed"]

        # The next pass, with the store answering again, takes the same run: its lease was given back.
        hold_first["on"] = False
        await coordinator.recover()
        # The decided run left discovery; the run that got no answer stayed a candidate.
        assert discovered == [{unanswered.id, answered.id}, {unanswered.id}]
        retaken = await sessions.get_run(unanswered.id)
        assert retaken.saga_state is RunSagaState.RECOVERY_REQUIRED
        assert retaken.recovery_required_reason is RecoveryRequiredReason.MISSING_BASELINE
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_a_damaged_run_whose_audit_store_gives_no_answer_stays_listed_and_ends_no_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    """The visit is kept out by an operation in the run's session, so the pass takes its second look."""
    engine, sessions = _sessions(tmp_path)
    run = await _running_run_without_baseline(engine, sessions)
    _order_candidates(monkeypatch, sessions, [])
    landscape_path, landscape_url, audit_engine = _sqlite_audit_store(tmp_path)
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url=landscape_url, create_tables=False, audit_engine=audit_engine
    )
    try:
        coordinator._set_aside(DamagedRunRecordError(str(run.id), error_type="ValueError"))
        with _held_exclusively(landscape_path), capture_logs() as logs:
            assert await coordinator.recover() == {str(run.id)}
        assert [(entry["event"], entry["run_id"]) for entry in logs if entry["event"].startswith("run_recovery")] == [
            ("run_recovery_deferred", str(run.id))
        ]
        assert execution.get_damaged_run_ids() == {str(run.id)}
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_the_hand_over_count_of_a_run_that_needs_its_user_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    """Such a run keeps status ``running`` for good, and no pass continues it again."""
    engine, sessions = _sessions(tmp_path)
    run = await _running_run_without_baseline(engine, sessions)
    _, landscape_url, _ = _sqlite_audit_store(tmp_path)
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url=landscape_url, create_tables=False
    )
    try:
        coordinator._handed_over[str(run.id)] = (1, 1)
        await coordinator.recover()
        after = await sessions.get_run(run.id)
        assert (after.status, after.saga_state) == ("running", RunSagaState.RECOVERY_REQUIRED)
        assert str(run.id) in coordinator._handed_over
        await coordinator.recover()
        assert coordinator._handed_over == {}
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_the_second_early_look_at_an_undecided_run_outlives_the_periodic_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "_EARLY_PASS_RETRY_SECONDS", 0.3)
    loop = asyncio.get_running_loop()
    early_passes = EarlyRecoveryPasses()
    coordinator = Mock(spec=RunRecoveryCoordinator)
    coordinator.recover = AsyncMock(spec=RunRecoveryCoordinator.recover, return_value=frozenset({"run"}))

    early_passes.request("run")
    await app_module._early_recovery_passes_until(loop.time() + 0.1, coordinator, early_passes, session_engine=sqlite_engine())
    assert coordinator.recover.await_count == 1

    # The periodic pass is due here; the time between it and the next one goes on where the last one stopped.
    await app_module._early_recovery_passes_until(loop.time() + 1.0, coordinator, early_passes, session_engine=sqlite_engine())
    assert coordinator.recover.await_count == 2, "one more look, and only one"
    assert all(call.kwargs == {"early": True} for call in coordinator.recover.await_args_list)


@pytest.mark.asyncio
async def test_the_pass_at_start_up_is_followed_by_one_more_and_only_one() -> None:
    """Also when that pass leaves a run undecided: the run of a server that lives is looked at once, not again and again."""
    loop = asyncio.get_running_loop()
    early_passes = EarlyRecoveryPasses()
    coordinator = Mock(spec=RunRecoveryCoordinator)
    coordinator.recover = AsyncMock(spec=RunRecoveryCoordinator.recover, return_value=frozenset({"run"}))
    early_passes.retry_at[None] = loop.time() + 0.2

    await app_module._early_recovery_passes_until(loop.time() + 1.0, coordinator, early_passes, session_engine=sqlite_engine())

    assert [call.kwargs for call in coordinator.recover.await_args_list] == [{"early": True}]
    assert early_passes.retry_at == {}


async def _run_periodic_passes(
    monkeypatch: pytest.MonkeyPatch, coordinator: RunRecoveryCoordinator, sessions: SessionServiceImpl, execution, *, passes: int
):
    """Run the real periodic task until ``passes`` recovery passes have returned, or until it ends by itself.

    The first result is what each of those passes returned.
    """
    returned: list[frozenset[str]] = []
    enough = asyncio.Event()
    recover = coordinator.recover

    async def counted_recover() -> None:
        returned.append(await recover())
        if len(returned) >= passes:
            enough.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(coordinator, "recover", counted_recover)
    task = asyncio.create_task(
        app_module._periodic_orphan_cleanup(
            sessions,
            execution,
            build_sessions_telemetry(),
            session_engine=sqlite_engine(),
            interval_seconds=0,
            max_age_seconds=900,
            recovery_coordinator=coordinator,
        )
    )
    waiter = asyncio.create_task(enough.wait())
    try:
        await asyncio.wait({task, waiter}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
        ended_with = task.exception() if task.done() and not task.cancelled() else None
        return returned, task.done(), ended_with
    finally:
        for pending in (task, waiter):
            pending.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)


@pytest.mark.asyncio
async def test_periodic_task_keeps_its_failure_budget_while_the_audit_store_gives_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    """More passes than the budget allows failures, every one against an absent audit store: the task lives."""
    engine, sessions = _sessions(tmp_path)
    run = await _running_run_without_baseline(engine, sessions)
    landscape_url = _postgres_url_where_nothing_listens()
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    coordinator = RunRecoveryCoordinator(
        sessions,
        execution,
        BlobServiceImpl(engine, tmp_path),
        landscape_url=landscape_url,
        create_tables=False,
        audit_engine=create_engine(landscape_url),
    )
    passes = app_module._ORPHAN_CLEANUP_ESCALATE_AT_FAILURES + 3
    try:
        with capture_logs() as logs:
            put_off, ended, ended_with = await _run_periodic_passes(monkeypatch, coordinator, sessions, execution, passes=passes)

        assert (ended, type(ended_with).__name__) == (False, "NoneType")
        deferred = [entry for entry in logs if entry["event"] == "run_recovery_deferred"]
        # Every pass looked at the run and put it off; the one wait is logged once.
        assert put_off == [frozenset({str(run.id)})] * passes
        assert [(entry["run_id"], entry["cause"]) for entry in deferred] == [(str(run.id), "audit_store_unanswered")]
        assert not [entry for entry in logs if entry["event"] in {"periodic_orphan_cleanup_failed", "periodic_orphan_cleanup_escalating"}]
        left = await sessions.get_run(run.id)
        assert (left.status, left.saga_state, left.recovery_required_reason) == ("running", run.saga_state, None)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_store_that_answers_with_damage_fails_the_visit_and_ends_neither_the_pass_nor_the_periodic_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    """Negative control: a file that is not a database is an answer, so no wait is reported, but one alert for the run."""
    engine, sessions = _sessions(tmp_path)
    run = await _running_run_without_baseline(engine, sessions)
    _, _, audit_engine = _sqlite_audit_store(tmp_path)
    damaged = tmp_path / "damaged.db"
    damaged.write_bytes(b"this is not a database file" * 400)
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    coordinator = RunRecoveryCoordinator(
        sessions,
        execution,
        BlobServiceImpl(engine, tmp_path),
        landscape_url=f"sqlite:///{damaged}",
        create_tables=False,
        audit_engine=audit_engine,
    )
    try:
        passes = app_module._ORPHAN_CLEANUP_ESCALATE_AT_FAILURES + 3
        with capture_logs() as logs:
            returned, ended, _ = await _run_periodic_passes(monkeypatch, coordinator, sessions, execution, passes=passes)
        assert (returned, ended) == ([frozenset()] * passes, False)
        assert [(entry["event"], entry["run_id"], entry["error_type"]) for entry in logs if entry["event"].startswith("run_recovery")] == [
            ("run_recovery_candidate_failed", str(run.id), "DatabaseError")
        ]
        left = await sessions.get_run(run.id)
        assert (left.status, left.saga_state, left.recovery_required_reason) == ("running", run.saga_state, None)
    finally:
        engine.dispose()


class _ConnectsNowhere:
    """A read connection provider whose database is a PostgreSQL address where nothing listens."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @property
    def is_read_only(self) -> bool:
        return True

    @contextmanager
    def read_only_connection(self):
        with self._engine.connect() as connection:
            yield connection


def _refused_connect() -> tuple[OperationalError, Engine]:
    engine = create_engine(_postgres_url_where_nothing_listens())
    with pytest.raises(OperationalError) as caught, engine.connect():
        pass
    return caught.value, engine


def _wrapped_by_a_repository_read() -> tuple[LandscapeRecordError, Engine]:
    """The real wrapping site (``ReadOnlyDatabaseOps.execute_fetchone``) over a real refused connect."""
    engine = create_engine(_postgres_url_where_nothing_listens())
    with pytest.raises(LandscapeRecordError) as caught:
        ReadOnlyDatabaseOps(_ConnectsNowhere(engine)).execute_fetchone(select(1))
    return caught.value, engine


async def _pass_with_observations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    execution_fixture: ExecutionTestCustody,
    *,
    audit_engine: Engine,
    observations: list[RecoveryObservation | Exception],
    cancelled_by_its_user: bool = False,
) -> tuple[RunRecord, RunRecord, list[str], list[str], Mock, AsyncMock]:
    """One real pass over one running run whose audit record reads as listed.

    Returns the run before and after, its events, the deferrals logged for it,
    the abandon and the hand-over (which declines).
    """
    engine, sessions = _sessions(tmp_path)
    # The abandon opens this store itself; only the listed reads fail. It and its payload binding are stand-ins.
    _, landscape_url, _ = _sqlite_audit_store(tmp_path)
    try:
        before = await _running_run_without_baseline(engine, sessions)
        if cancelled_by_its_user:
            with engine.connect() as connection:
                owner = connection.execute(select(sessions_table).where(sessions_table.c.id == str(before.session_id))).one()
            before = await sessions.request_run_cancellation(
                before.id, session_id=before.session_id, user_id=owner.user_id, auth_provider_type=owner.auth_provider_type
            )
        monkeypatch.setattr(recovery, "observe_run", Mock(spec=recovery.observe_run, side_effect=observations))
        abandon = Mock(spec=recovery.abandon_leaderless_run)
        monkeypatch.setattr(recovery, "abandon_leaderless_run", abandon)
        execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
        hand_over = AsyncMock(spec=execution.recover_run, return_value=False)
        monkeypatch.setattr(execution, "recover_run", hand_over)
        monkeypatch.setattr(execution, "recovery_payload_binding", Mock(spec=execution.recovery_payload_binding))
        coordinator = RunRecoveryCoordinator(
            sessions,
            execution,
            BlobServiceImpl(engine, tmp_path),
            landscape_url=landscape_url,
            create_tables=False,
            audit_engine=audit_engine,
        )
        with capture_logs() as logs:
            await coordinator.recover()
        assert recovery.observe_run.call_count == len(observations)
        deferred = [entry["run_id"] for entry in logs if entry["event"] == "run_recovery_deferred"]
        return before, await sessions.get_run(before.id), _run_events(engine, before.id), deferred, abandon, hand_over
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_no_answer_wrapped_by_a_repository_read_leaves_the_run_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    no_answer, audit_engine = _wrapped_by_a_repository_read()
    before, after, events, deferred, _, _ = await _pass_with_observations(
        tmp_path, monkeypatch, execution_fixture, audit_engine=audit_engine, observations=[no_answer]
    )
    assert deferred == [str(before.id)]
    assert (after.status, after.saga_state, after.recovery_required_reason, events) == ("running", before.saga_state, None, [])


@pytest.mark.asyncio
async def test_no_answer_after_the_pass_ended_the_audit_record_leaves_the_session_record_for_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    """The abandon stands; Sessions is not told an outcome that this pass could not read back."""
    no_answer, audit_engine = _refused_connect()
    mid_read = RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=False)
    before, after, events, deferred, abandon, hand_over = await _pass_with_observations(
        tmp_path, monkeypatch, execution_fixture, audit_engine=audit_engine, observations=[mid_read, no_answer]
    )
    abandon.assert_called_once()
    hand_over.assert_not_awaited()
    assert deferred == [str(before.id)]
    assert (after.status, after.saga_state, after.recovery_required_reason, after.error, events) == (
        "running",
        before.saga_state,
        None,
        None,
        [],
    )


@pytest.mark.asyncio
async def test_no_answer_after_a_declined_hand_over_keeps_the_users_cancel_for_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    no_answer, audit_engine = _refused_connect()
    live = RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=True)
    before, after, events, deferred, abandon, hand_over = await _pass_with_observations(
        tmp_path,
        monkeypatch,
        execution_fixture,
        audit_engine=audit_engine,
        observations=[live, no_answer],
        cancelled_by_its_user=True,
    )
    hand_over.assert_awaited_once()
    abandon.assert_not_called()
    assert deferred == [str(before.id)]
    assert before.saga_state is RunSagaState.CANCEL_PENDING
    assert (after.status, after.saga_state, after.cancel_requested_at, events) == (
        "running",
        RunSagaState.CANCEL_PENDING,
        before.cancel_requested_at,
        [],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", [None, ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED])
@pytest.mark.parametrize("question", ["observe_run", "interrupted_by_its_owner"])
@pytest.mark.parametrize("answers_with_damage", [False, True])
async def test_a_refused_resume_is_decided_later_when_the_audit_store_gives_no_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    execution_fixture: ExecutionTestCustody,
    question: str,
    cause: ResumeRefusalCause | None,
    answers_with_damage: bool,
) -> None:
    """The run a server stopped in order meets a refusal at its hand-over; whichever read stays open, nothing is recorded."""
    failure: DatabaseError
    failure, audit_engine = _refused_connect()
    if answers_with_damage:
        damaged = tmp_path / "damaged.db"
        damaged.write_bytes(b"this is not a database file" * 400)
        audit_engine = create_engine(f"sqlite:///{damaged}")
        with pytest.raises(DatabaseError) as damage, audit_engine.connect() as connection:
            connection.execute(select(sessions_table.c.id))
        failure = damage.value
    stopped = RecoveryObservation(RunStatus.INTERRUPTED, False, None, sources_complete=True)
    reads: dict[str, Mock] = {
        "observe_run": Mock(spec=recovery.observe_run, return_value=stopped),
        "interrupted_by_its_owner": Mock(spec=recovery.interrupted_by_its_owner, return_value=True),
    }
    reads[question].side_effect = failure
    for name, read in reads.items():
        monkeypatch.setattr(recovery, name, read)
    engine, sessions = _sessions(tmp_path)
    try:
        before = await _running_run_without_baseline(engine, sessions)
        execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
        monkeypatch.setattr(execution, "_session_service", sessions)
        monkeypatch.setattr(execution, "_audit_engine", audit_engine)
        lease = Mock(spec=SessionOperationLease)
        if answers_with_damage:
            with pytest.raises(DatabaseError) as raised:
                await execution._settle_worker_recovery_refusal(before.id, lease, cause)
            assert raised.value is failure
        else:
            decided = await execution._settle_worker_recovery_refusal(before.id, lease, cause)
            assert decided is WorkerRecoveryRefusalResult.DEFER_TO_RECOVERY
        assert reads[question].call_count == 1
        after = await sessions.get_run(before.id)
        assert (after.status, after.saga_state, after.recovery_required_reason, after.error, _run_events(engine, before.id)) == (
            "running",
            before.saga_state,
            None,
            None,
            [],
        )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_refused_settlement_defers_both_the_visit_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    from elspeth.web.execution.settlement import RecoveryDeferralCause, RunRecoveryDeferred

    engine, sessions = _sessions(tmp_path)
    try:
        before = await _running_run_without_baseline(engine, sessions)
        execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
        monkeypatch.setattr(execution, "_session_service", sessions)
        monkeypatch.setattr(execution, "_audit_engine", engine)
        failure = sqlite_driver_error(tmp_path, "read-only")
        coordinator = RunRecoveryCoordinator(
            sessions, execution, Mock(spec=BlobServiceImpl), landscape_url=str(engine.url), create_tables=False, audit_engine=engine
        )
        report = create_autospec(coordinator.takeover_got_no_answer)
        monkeypatch.setattr(execution, "_takeover_got_no_answer", report)
        with pytest.raises(RunRecoveryDeferred) as deferred:
            coordinator._defer_if_unanswered(failure)
        assert deferred.value.cause is RecoveryDeferralCause.STORE_WRITE_REFUSED
        with monkeypatch.context() as refusal:
            refusal.setattr(sessions, "get_run", create_autospec(sessions.get_run, side_effect=failure))
            result = await execution._settle_worker_recovery_refusal(before.id, Mock(spec=SessionOperationLease), None)
        assert result is WorkerRecoveryRefusalResult.DEFER_TO_RECOVERY
        report.assert_called_once_with(str(before.id), RecoveryDeferralCause.STORE_WRITE_REFUSED)
        assert (await sessions.get_run(before.id)).status == "running"
        assert _run_events(engine, before.id) == []
    finally:
        engine.dispose()


def test_refused_connect_is_no_answer_as_raised_and_one_hop_down() -> None:
    raw, engine = _refused_connect()
    assert audit_store_did_not_answer(raw, engine) is True

    wrapped, engine = _wrapped_by_a_repository_read()
    assert isinstance(wrapped.__cause__, OperationalError)
    assert audit_store_did_not_answer(wrapped, engine) is True


def test_a_pool_without_a_free_connection_is_no_answer_as_the_engine_judges_it(tmp_path: Path) -> None:
    """The engine leaves a run for it. A worker that called it an answer would log that run as failed."""
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", pool_size=1, max_overflow=0, pool_timeout=0)
    try:
        with engine.connect(), pytest.raises(PoolTimeoutError) as raised:
            engine.connect()
        assert store_unanswered_reason(raised.value) == "pool_timeout"
        # A visit must name the same ownerless timeout as the worker or every pass will announce a new fault.
        assert recovery.recovery_deferral_cause(raised.value) is recovery.RecoveryDeferralCause.POOL_UNANSWERED
        assert audit_store_did_not_answer(raised.value, engine) is True
        wrapped = LandscapeRecordError("a repository read")
        wrapped.__cause__ = raised.value
        assert audit_store_did_not_answer(wrapped, engine) is True
    finally:
        engine.dispose()


def test_no_chain_longer_than_one_hop_is_walked() -> None:
    wrapped, engine = _wrapped_by_a_repository_read()
    try:
        raise LandscapeRecordError("a second repository layer") from wrapped
    except LandscapeRecordError as twice_wrapped:
        assert audit_store_did_not_answer(twice_wrapped, engine) is False
    try:
        raise AuditIntegrityError("an integrity failure that happens to follow a refused connect") from wrapped.__cause__
    except AuditIntegrityError as other_class:
        assert audit_store_did_not_answer(other_class, engine) is False


def test_an_answer_is_never_no_answer(tmp_path: Path) -> None:
    _, _, engine = _sqlite_audit_store(tmp_path)
    damaged = tmp_path / "damaged.db"
    damaged.write_bytes(b"this is not a database file" * 400)
    with pytest.raises(DatabaseError) as damage:
        recovery.observe_run(f"sqlite:///{damaged}", "run-x", create_tables=False)
    assert audit_store_did_not_answer(damage.value, engine) is False
    assert audit_store_did_not_answer(RuntimeError("database is locked"), engine) is False
    assert audit_store_did_not_answer(AuditIntegrityError("database is locked"), engine) is False
    assert audit_store_did_not_answer(LandscapeRecordError("no cause at all"), engine) is False


def test_a_driver_error_is_judged_only_by_an_engine_of_its_own_driver() -> None:
    """A psycopg error handed to a psycopg2 engine is not recognised, so it stays an error."""
    raw, _ = _refused_connect()
    other_driver = create_engine("postgresql+psycopg2://elspeth@127.0.0.1:1/landscape")
    assert audit_store_did_not_answer(raw, other_driver) is False
