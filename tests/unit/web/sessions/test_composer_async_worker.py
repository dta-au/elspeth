"""Production-path detached work and exact progress custody controls."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, literal_column, update
from sqlalchemy.exc import DisconnectionError, InterfaceError, InternalError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from structlog.testing import capture_logs

from elspeth.contracts.composer_progress import ComposerProgressEvent
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer.progress import ComposerProgressRegistry
from elspeth.web.coordination.composer_operation_authority import (
    ComposerAsyncOperationAuthority,
    derive_proposal_composer_binding_on_connection,
)
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.coordination.repository import SessionOperationConflictError, SessionOperationRecordDamagedError
from elspeth.web.coordination.upkeep_engine import lease_upkeep_authority
from elspeth.web.process_recovery import ProcessRecovery
from elspeth.web.process_watchdog_codec import RecoveryReason
from elspeth.web.required_work import RequiredWorkSource, required_failure_leaves
from elspeth.web.sessions import composer_async_worker as worker_module
from elspeth.web.sessions.composer_async_worker import _POLL_MAX_CONSECUTIVE_TRANSIENT_FAILURES, ComposerAsyncWorker
from elspeth.web.sessions.composer_operations import ComposerOperationError, ComposerTurnDeadlineExpired, composer_operation_request_hash
from elspeth.web.sessions.models import composer_async_operations_table, session_operation_fences_table
from elspeth.web.sessions.schemas import SendMessageRequest
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.sqlite_driver_errors import sqlite_driver_error
from tests.unit.web.sessions.test_freeform_route_custody import _AuditedComposer
from tests.unit.web.sessions.test_freeform_route_custody import _file_app as _fixture_file_app


class _BudgetedComposer(_AuditedComposer):
    async def compose(self, *args, budget_seconds: float | None = None, **kwargs):
        assert budget_seconds is not None and budget_seconds > 0
        return await super().compose(*args, **kwargs)


class _HeldComposer(_BudgetedComposer):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.dispatches = 0

    async def compose(self, *args, **kwargs):
        self.dispatches += 1
        self.entered.set()
        await self.release.wait()
        return await super().compose(*args, **kwargs)


def _file_app(tmp_path):
    app, service, engine, _composer = _fixture_file_app(tmp_path)
    composer = _BudgetedComposer()
    app.state.composer_service = composer
    return app, service, engine, composer


@dataclass
class _SnapshotFactory:
    original: object

    def for_user_id(self, user_id):
        return self.original(UserIdentity(user_id=user_id, username=user_id))


@pytest.mark.asyncio
async def test_exact_progress_recompose_custody_and_finished_lease() -> None:
    registry = ComposerProgressRegistry()
    first = await registry.start_request("session", "alice")
    one = await registry.claim_request(
        session_id="session",
        user_id="alice",
        request_id="same-user",
        lease=first,
        operation_id="first",
        session_operation_id="sol-first",
        session_operation_epoch=1,
    )
    second = await registry.start_request("session", "alice")
    two = await registry.claim_request(
        session_id="session",
        user_id="alice",
        request_id="same-user",
        lease=second,
        operation_id="second",
        session_operation_id="sol-second",
        session_operation_epoch=2,
    )
    event = ComposerProgressEvent(phase="calling_model", headline="Safe model call")
    await two(event)
    await one(ComposerProgressEvent(phase="using_tools", headline="Stale tools"))
    assert (
        await registry.get_for_operation(
            session_id="session", user_id="alice", operation_id="first", session_operation_id="sol-first", session_operation_epoch=1
        )
        is None
    )
    snapshot = await registry.get_for_operation(
        session_id="session", user_id="alice", operation_id="second", session_operation_id="sol-second", session_operation_epoch=2
    )
    assert snapshot is not None and snapshot.headline == event.headline and snapshot.request_token == second.request_token
    await registry.finish_request(second)
    await two(ComposerProgressEvent(phase="using_tools", headline="After lease finish"))
    assert (await registry.get_latest("session")).headline == event.headline
    await registry.finish_request(first)


def _worker(app, authority, *, scan_interval_seconds: float = 0.01) -> ComposerAsyncWorker:
    app.state.plugin_snapshot_factory = _SnapshotFactory(app.state.plugin_snapshot_factory)
    instance_draining = threading.Event()
    return ComposerAsyncWorker(
        app=app,
        authority=authority,
        concurrency=2,
        scan_interval_seconds=scan_interval_seconds,
        claim_lease_seconds=30,
        drain_seconds=0.05,
        owner_instance_id=app.state.session_service.session_operation_owner_instance_id,
        process_recovery=ProcessRecovery(watchdog=OwnedTestProcessWatchdog(instance_draining), instance_draining=instance_draining),
        instance_draining=instance_draining,
    )


async def _admit(app, service, authority, *, operation_id: str, deadline_seconds: float = 85.0):
    session = await service.create_session("alice", "Owned job", app.state.settings.auth_provider)
    request = SendMessageRequest(operation_id=operation_id, content="Answer plainly", state_id=None)
    record, fresh = authority.admit(
        quota=app.state.rate_limiter.composer_admission,
        session_id=session.id,
        operation_id=operation_id,
        kind="compose_message",
        request_hash=composer_operation_request_hash(session_id=session.id, kind="compose_message", request=request),
        actor_user_id="alice",
        request_id="accepted-request",
        base_state_id=None,
        request_json=request.model_dump_json(),
        deadline_seconds=deadline_seconds,
        max_nonterminal=64,
        auth_provider_type=app.state.settings.auth_provider,
    )
    assert fresh
    return record


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_turn_caller", (False, True))
@pytest.mark.parametrize("failure_kind", ("settlement", "deadline", "sql-deadline", "settlement-with-deadline"))
async def test_worker_retains_late_original_cause_after_durable_call_cohort(
    tmp_path, monkeypatch: pytest.MonkeyPatch, cancel_turn_caller, failure_kind
):
    import json
    from dataclasses import replace
    from uuid import UUID

    from sqlalchemy import event

    from elspeth.contracts.errors import ComposerOwnedSettlementFailure
    from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
    from elspeth.web.coordination import composer_operation_authority
    from elspeth.web.sessions import composer_turn
    from elspeth.web.sessions.composer_operations import ComposerTurnDeadlineExpired
    from elspeth.web.sessions.routes._helpers import _persist_turn_audit_cohort
    from tests.unit.web.sessions.test_freeform_route_custody import _ActualCustodyGate

    app, service, engine, composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    actual_compose = composer.compose
    captured = []
    turn_tasks = []
    actual_capture = worker_module.capture_failure_facts
    original_failure = RuntimeError("B7_LATE_ORIGINAL_CANARY")
    deadline_only = failure_kind in ("deadline", "sql-deadline")
    projection_sql = threading.local()
    observed_sql_deadlines = []

    def capture_projection_connection(conn, *_args):
        projection_sql.connection = conn

    event.listen(engine, "before_cursor_execute", capture_projection_connection)
    caller_marker = "B7_CALLER_CANCEL_CANARY"
    gate = _ActualCustodyGate(asyncio.get_running_loop())
    worker = _worker(app, authority)
    app.state.composer_async_worker = worker
    gate.install(app, service, engine, monkeypatch, "projection")

    async def compose(*args, **kwargs):
        # This existing composer fake returns one synthetic audited call. Settle
        # it once before the actual post-provider transaction can fail.
        turn_tasks.append(asyncio.current_task())
        result = await actual_compose(*args, **kwargs)
        await _persist_turn_audit_cohort(
            service,
            UUID(kwargs["session_id"]),
            (),
            result.llm_calls,
            tool_composition_state_id=None,
            llm_composition_state_id=None,
            plugin_crash_pending=False,
            required_audit=True,
            required_work=kwargs["required_work"].coordinator,
            session_operation_context=kwargs["session_operation_context"],
        )
        return replace(result, llm_calls=())

    def fail_projection(*args, **kwargs):
        gate.park_sql()
        if failure_kind == "sql-deadline":
            connection = projection_sql.connection
            actual_now = composer_operation_authority.database_now

            def expired_on_projection_connection(conn):
                return record.deadline_at if conn is connection else actual_now(conn)

            with monkeypatch.context() as cutoff:
                cutoff.setattr(composer_operation_authority, "database_now", expired_on_projection_connection)
                try:
                    composer_operation_authority.require_composer_operation_mutation_on_connection(connection, gate.leases[0].context)
                except ComposerTurnDeadlineExpired as expired:
                    observed_sql_deadlines.append(expired)
                    raise
            raise AssertionError("The actual SQL mutation boundary admitted an expired job")
        raise original_failure

    def capture(root):
        captured.append(root)
        return actual_capture(root)

    monkeypatch.setattr(composer, "compose", compose)
    monkeypatch.setattr(composer_turn, "_message_with_state_response", fail_projection)
    monkeypatch.setattr(worker_module, "capture_failure_facts", capture)
    drive = None
    try:
        record = await _admit(app, service, authority, operation_id=str(uuid4()))
        if failure_kind not in ("settlement", "sql-deadline"):
            deadline = ComposerTurnDeadlineExpired(
                session_id=record.session_id,
                operation_id=record.operation_id,
                remaining_seconds=-0.01,
                budget_seconds_at_running=85.0,
            )
            if failure_kind == "deadline":
                original_failure = deadline
            else:
                original_failure.__cause__ = deadline
        drive = asyncio.create_task(worker.run_until_idle())
        await asyncio.wait_for(gate.entered.wait(), timeout=60)
        if cancel_turn_caller:
            assert turn_tasks[0] is gate.owners[0], "Composer runs inline in the actual operation/turn caller"
            turn_tasks[0].cancel(caller_marker)
            await asyncio.sleep(0)
        assert not drive.done()
        gate.release.set()
        await asyncio.wait_for(drive, timeout=60)
        terminal = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert terminal.status == "failed"
        assert terminal.failure_code == ("deadline_expired" if deadline_only else "operation_failed")
        assert composer.calls == 1
        assert len(captured) == 1
        originals = []
        pending = captured.copy()
        while pending:
            root = pending.pop()
            if any(root is earlier for earlier in originals):
                continue
            originals.append(root)
            if isinstance(root, BaseExceptionGroup):
                pending.extend(root.exceptions)
            if root.__cause__ is not None:
                pending.append(root.__cause__)
            if root.__context__ is not None:
                pending.append(root.__context__)
        expected_original = observed_sql_deadlines[0] if failure_kind == "sql-deadline" else original_failure
        assert any(root is expected_original for root in originals)
        if failure_kind == "sql-deadline":
            assert len(observed_sql_deadlines) == 1
            assert expected_original.session_id == record.session_id and expected_original.operation_id == record.operation_id
            assert expected_original.remaining_seconds == 0
        assert any(isinstance(root, asyncio.CancelledError) and root.args == (caller_marker,) for root in originals) is cancel_turn_caller
        owned = [root for root in originals if type(root) is ComposerOwnedSettlementFailure]
        if deadline_only:
            assert owned == []
        else:
            (owned_primary,) = owned
            if cancel_turn_caller:
                assert isinstance(owned_primary.__cause__, BaseExceptionGroup)
                original_cause, joined_cancellation = owned_primary.__cause__.exceptions
                assert original_cause is original_failure
                assert joined_cancellation in originals and joined_cancellation.args == (caller_marker,)
            else:
                assert owned_primary.__cause__ is original_failure
        rows = await service.get_messages(record.session_id, limit=None)
        assert not [row for row in rows if row.role == "assistant"]
        calls = [item for row in rows for item in row.tool_calls or () if item.get("_kind") == "llm_call_audit"]
        assert len(calls) == 1
        private = [item for row in rows for item in row.tool_calls or () if item.get("_kind") == "composer_diagnostic_evidence"]
        evidence = [ComposerDiagnosticEvidence.from_envelope(item, expected_session_id=str(record.session_id)) for item in private]
        (failure_evidence,) = [item for item in evidence if item.status == "operation_failure"]
        selected = ComposerOperationError.model_validate_json(terminal.result_json, strict=True)
        assert selected.http_status == (504 if deadline_only else 500)
        assert json.loads(failure_evidence.arguments.content)["diagnostic_id"] == selected.diagnostic_id
        assert ("B7_LATE_ORIGINAL_CANARY" in failure_evidence.result.content) is not deadline_only
        assert ("Composer job budget expired before provider dispatch" in failure_evidence.result.content) is (failure_kind != "settlement")
        assert (caller_marker in failure_evidence.result.content) is cancel_turn_caller
        assert "B7_LATE_ORIGINAL_CANARY" not in terminal.result_json and caller_marker not in terminal.result_json
    finally:
        gate.release.set()
        if drive is not None and not drive.done():
            await asyncio.wait_for(drive, timeout=60)
        engine.dispose()
        event.remove(engine, "before_cursor_execute", capture_projection_connection)


@pytest.mark.asyncio
async def test_worker_completes_admitted_job_with_one_provider_call(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.sessions import composer_async_worker as worker_module

    failures = []
    project = worker_module.project_composer_operation_error

    def capture_failure(exc, **kwargs):
        failures.append(exc)
        return project(exc, **kwargs)

    monkeypatch.setattr(worker_module, "project_composer_operation_error", capture_failure)
    app, service, engine, composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    try:
        record = await _admit(app, service, authority, operation_id=str(uuid4()))
        worker = _worker(app, authority)
        await worker.run_until_idle()
        current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert not failures, failures
        assert current is not None and current.status == "completed", current
        assert composer.calls == 1
        assert len([row for row in await service.get_messages(record.session_id, limit=None) if row.role == "user"]) == 1
        assert not worker._jobs
        saved_hash = current.result_sha256
        from elspeth.web.sessions.composer_operation_errors import request_cancelled_error

        late = authority.request_cancel(
            session_id=record.session_id, operation_id=record.operation_id, cancelled_failure=request_cancelled_error
        )
        assert late is not None and late.status == "completed" and late.result_sha256 == saved_hash
        assert late.cancel_requested_at is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ("stop", "shutdown"))
async def test_running_stop_and_shutdown_have_distinct_durable_causes(tmp_path, cause: str) -> None:
    from elspeth.web.sessions.composer_operation_errors import request_cancelled_error

    app, service, engine, _composer = _file_app(tmp_path)
    held = _HeldComposer()
    app.state.composer_service = held
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    task = None
    try:
        record = await _admit(app, service, authority, operation_id=str(uuid4()))
        worker = _worker(app, authority)
        task = asyncio.create_task(worker.run_until_idle())
        await asyncio.wait_for(held.entered.wait(), timeout=60)
        if cause == "stop":
            authority.request_cancel(
                session_id=record.session_id, operation_id=record.operation_id, cancelled_failure=request_cancelled_error
            )
            assert worker.signal_local_cancel(session_id=record.session_id, operation_id=record.operation_id)
        else:
            await worker.stop()
        await asyncio.wait_for(task, timeout=60)
        current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert current is not None and current.status == "failed"
        assert current.failure_code == ("request_cancelled" if cause == "stop" else "worker_lost")
        assert (current.cancel_requested_at is not None) == (cause == "stop")
        assert current.result_json is not None
        error = ComposerOperationError.model_validate_json(current.result_json, strict=True)
        assert error.http_status == (499 if cause == "stop" else 503)
        assert error.body["detail"] == (
            "The composer request was stopped."
            if cause == "stop"
            else "The server stopped while composing this request. Reload to see what was saved, then resubmit."
        )
        assert held.dispatches == 1
        assert not worker._jobs
    finally:
        if task is not None and not task.done():
            held.release.set()
            await asyncio.wait_for(task, timeout=60)
        engine.dispose()


@pytest.mark.asyncio
async def test_running_deadline_keeps_truthful_durable_detail(tmp_path) -> None:
    app, service, engine, _composer = _file_app(tmp_path)
    held = _HeldComposer()
    app.state.composer_service = held
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    task = None
    try:
        record = await _admit(app, service, authority, operation_id=str(uuid4()), deadline_seconds=1.5)
        worker = _worker(app, authority)
        task = asyncio.create_task(worker.run_until_idle())
        await asyncio.wait_for(held.entered.wait(), timeout=5)
        running = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert running is not None and running.status == "running" and running.started_at is not None
        await asyncio.wait_for(task, timeout=8)
        terminal = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert terminal is not None and terminal.status == "failed" and terminal.failure_code == "deadline_expired"
        assert terminal.result_json is not None
        error = ComposerOperationError.model_validate_json(terminal.result_json, strict=True)
        assert error.http_status == 504 and error.error_type == "composer_operation_deadline_expired"
        assert error.body == {
            "error_type": "composer_operation_deadline_expired",
            "detail": "The composer request timed out. Reload to review the current session state before resubmitting.",
            "timeout_seconds": 1.5,
            "request_id": "accepted-request",
        }
        assert held.dispatches == 1 and not worker._jobs
    finally:
        if task is not None and not task.done():
            held.release.set()
            await asyncio.wait_for(task, timeout=60)
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline_source", ["timeout", "watcher"])
async def test_owned_running_timeout_classifies_retained_preexpiry_sql_snapshot(tmp_path, monkeypatch, deadline_source) -> None:
    app, service, engine, _composer = _file_app(tmp_path)
    canonical_snapshot_factory = app.state.plugin_snapshot_factory
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    active_task = None
    active_held = None
    try:
        # Keep the original real-clock setup. A retained pre-await SQL snapshot
        # controls classification independently of the actual later cancellation
        # and settlement clocks; it never enters live terminal settlement.
        with engine.connect() as conn:
            previous = database_now(conn)
        for _poll in range(150):
            await asyncio.sleep(0.01)
            with engine.connect() as conn:
                current_time = database_now(conn)
            if current_time > previous:
                break
        else:
            raise AssertionError("SQLite clock did not advance during bounded deadline setup")
        held = _HeldComposer()
        active_held = held
        app.state.composer_service = held
        record = await _admit(app, service, authority, operation_id=str(uuid4()), deadline_seconds=2.1)
        app.state.plugin_snapshot_factory = canonical_snapshot_factory
        worker = _worker(app, authority)
        selections = []
        early_snapshots = []
        body_cancellations = []
        body_cancel_clocks = []
        handoff_clocks = []
        owned_timeouts = []
        watcher_deadlines = []
        post_read_remaining = []
        original_select = worker._failure_for
        original_owned_failure = worker_module._owned_deadline_failure
        original_watch = worker._watch
        original_read = worker_module.ComposerOperationWatchReader.read
        original_cadence = worker_module.ComposerOperationWatchReader.wait_watch_cadence
        original_timeout = asyncio.timeout
        original_compose = held.compose
        admitted_operation_id = record.operation_id

        async def observe_body_cancellation(*args, **kwargs):
            early_snapshots.append(authority.get_with_database_now(session_id=record.session_id, operation_id=record.operation_id))
            try:
                return await original_compose(*args, **kwargs)
            except asyncio.CancelledError as original:
                body_cancellations.append(original)
                body_cancel_clocks.append(
                    authority.get_with_database_now(session_id=record.session_id, operation_id=record.operation_id)[1]
                )
                raise

        def observe_selection(current, now, exc, **kwargs):
            if current.operation_id == admitted_operation_id:
                selections.append((now, exc))
            return original_select(current, now, exc, **kwargs)

        def observe_owned_failure(original, *, timeout_scope, record, anchor):
            converted = original_owned_failure(original, timeout_scope=timeout_scope, record=record, anchor=anchor)
            if record.operation_id == admitted_operation_id:
                owned_timeouts.append((timeout_scope, original))
                handoff_clocks.append(authority.get_with_database_now(session_id=record.session_id, operation_id=record.operation_id)[1])
            return converted

        async def observe_watch(*args, **kwargs):
            try:
                return await original_watch(*args, **kwargs)
            except ComposerTurnDeadlineExpired as watcher_failure:
                watcher_deadlines.append(watcher_failure)
                raise

        async def wait_for_owned_timeout(reader):
            # Retain the existing real cadence/private-cleanup provenance while
            # letting owned timeout win this independent control.
            while True:
                await original_cadence(reader)

        async def resume_read_after_deadline(reader):
            current, now = await original_read(reader)
            remaining = reader.anchor.remaining_seconds(monotonic_now=worker_module.time.monotonic())
            assert remaining > 0
            post_read_remaining.append(remaining)
            # The existing watcher control retains its actual SQL result across
            # scheduling delay to exercise post-read expiry, not submission cutoff.
            await asyncio.sleep(remaining + 0.02)
            return current, now

        def later_owned_timeout(delay):
            return original_timeout(None if delay is None else delay + 2.0)

        with monkeypatch.context() as patcher:
            patcher.setattr(held, "compose", observe_body_cancellation)
            patcher.setattr(worker, "_failure_for", observe_selection)
            patcher.setattr(worker_module, "_owned_deadline_failure", observe_owned_failure)
            patcher.setattr(worker, "_watch", observe_watch)
            if deadline_source == "timeout":
                patcher.setattr(worker_module.ComposerOperationWatchReader, "wait_watch_cadence", wait_for_owned_timeout)
            else:
                patcher.setattr(worker_module.ComposerOperationWatchReader, "read", resume_read_after_deadline)
                patcher.setattr(asyncio, "timeout", later_owned_timeout)
            active_task = asyncio.create_task(worker.run_until_idle())
            await asyncio.wait_for(held.entered.wait(), timeout=5)
            coordinator = worker._required_coordinators[(record.session_id, record.operation_id)]
            await asyncio.wait_for(active_task, timeout=8)
        terminal = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert terminal is not None and terminal.status == "failed"
        assert held.dispatches == 1 and not worker._jobs
        assert len(selections) == len(early_snapshots) == len(body_cancellations) == len(body_cancel_clocks) == len(handoff_clocks) == 1
        observed_now, failure = selections[0]
        early_current, early_now = early_snapshots[0]
        assert early_current is not None and early_current.status == "running"
        print(
            "deadline_control_clocks",
            deadline_source,
            early_now.isoformat(),
            record.deadline_at.isoformat(),
            body_cancel_clocks[0].isoformat(),
            handoff_clocks[0].isoformat(),
            observed_now.isoformat(),
        )
        assert early_now < record.deadline_at
        assert early_now <= body_cancel_clocks[0] <= handoff_clocks[0] <= observed_now
        deadlines = tuple(leaf for leaf in required_failure_leaves(failure) if isinstance(leaf, ComposerTurnDeadlineExpired))
        assert len(deadlines) == 1, tuple(required_failure_leaves(failure))
        assert len(owned_timeouts) == 1
        actual_scope, scoped_original = owned_timeouts[0]
        assert actual_scope is not None
        turn_tickets = tuple(
            ticket for ticket in coordinator.tickets if ticket.key.source is RequiredWorkSource.REQUIRED_CONTINUATION_PRODUCER
        )
        assert len(turn_tickets) == 1 and turn_tickets[0].complete
        assert any(error is scoped_original for error in turn_tickets[0].errors)
        if deadline_source == "timeout":
            original_timeout_error = deadlines[0].__cause__
            assert type(original_timeout_error) is TimeoutError
            assert actual_scope.expired() is True
            assert scoped_original is original_timeout_error
            assert original_timeout_error.__cause__ is body_cancellations[0]
            assert not watcher_deadlines and not post_read_remaining
        else:
            assert actual_scope.expired() is False
            assert isinstance(scoped_original, asyncio.CancelledError)
            assert scoped_original is body_cancellations[0]
            assert len(watcher_deadlines) == 1 and deadlines[0] is watcher_deadlines[0]
            assert len(post_read_remaining) == 1 and post_read_remaining[0] > 0
            assert deadlines[0].session_id == record.session_id
            assert deadlines[0].operation_id == record.operation_id
            assert deadlines[0].remaining_seconds <= 0
            assert deadlines[0].budget_seconds_at_running > 0
        # Exercise retained-preexpiry-snapshot classification independently after
        # physical cleanup, with actual joined failure objects. This is not a
        # fresh SQL sample at cancellation; no live coordinator is altered.
        assert (record.session_id, record.operation_id) not in worker._required_coordinators
        assert original_select(early_current, early_now, failure).failure_code == "deadline_expired"
        assert original_select(early_current, early_now, scoped_original).failure_code != "deadline_expired"
        assert terminal.failure_code == "deadline_expired"
        assert terminal.result_json is not None
        error = ComposerOperationError.model_validate_json(terminal.result_json, strict=True)
        assert error.http_status == 504 and error.error_type == "composer_operation_deadline_expired"
    finally:
        if active_task is not None and not active_task.done():
            assert active_held is not None
            active_held.release.set()
            await asyncio.wait_for(active_task, timeout=60)
        app.state.plugin_snapshot_factory = canonical_snapshot_factory
        engine.dispose()


@pytest.mark.asyncio
async def test_queued_deadline_reaper_makes_zero_provider_calls(tmp_path) -> None:
    app, service, engine, composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    try:
        record = await _admit(app, service, authority, operation_id=str(uuid4()), deadline_seconds=0.01)
        for _ in range(50):
            _current, database_now = authority.get_with_database_now(session_id=record.session_id, operation_id=record.operation_id)
            if database_now >= record.deadline_at:
                break
            await asyncio.sleep(0.05)
        assert database_now >= record.deadline_at
        await _worker(app, authority).run_until_idle()
        current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert current is not None and current.failure_code == "deadline_expired"
        assert current.started_at is None
        assert current.result_json is not None
        error = ComposerOperationError.model_validate_json(current.result_json, strict=True)
        assert error.http_status == 504 and error.error_type == "composer_operation_deadline_expired"
        assert error.body == {
            "error_type": "composer_operation_deadline_expired",
            "detail": "The composer request timed out. Reload to review the current session state before resubmitting.",
            "timeout_seconds": 0.01,
            "request_id": "accepted-request",
        }
        assert composer.calls == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_cancel_unclaimed_job_never_dispatches_provider(tmp_path) -> None:
    from elspeth.web.sessions.composer_operation_errors import request_cancelled_error

    app, service, engine, composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    try:
        record = await _admit(app, service, authority, operation_id=str(uuid4()))
        authority.request_cancel(session_id=record.session_id, operation_id=record.operation_id, cancelled_failure=request_cancelled_error)
        await _worker(app, authority).run_until_idle()
        current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert current is not None and current.failure_code == "request_cancelled"
        assert composer.calls == 0
    finally:
        engine.dispose()


def _transient_claim_error() -> OperationalError:
    return OperationalError("UPDATE composer_operations", {}, Exception("database is locked"))


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_before_stop", [True, False])
async def test_poll_loop_normal_shutdown_does_not_report_worker_loss(tmp_path, monkeypatch, finish_before_stop: bool) -> None:
    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    worker = _worker(app, authority)
    recovery = worker._process_recovery
    scanned = asyncio.Event()
    claim = worker._claim_once

    async def scan() -> int:
        count = await claim()
        scanned.set()
        return count

    monkeypatch.setattr(worker, "_claim_once", scan)
    try:
        with capture_logs() as logs:
            worker.start()
            await asyncio.wait_for(scanned.wait(), timeout=60)
            recovery.begin_shutdown()
            if finish_before_stop:
                # The application awaits membership drain before stopping the worker.
                worker.notify_work()
                assert worker._loop_task is not None
                await worker._loop_task
            await worker.stop()
            await recovery.join_escalation()
            worker.assert_shutdown_complete()
        assert not [entry for entry in logs if entry["event"] == "composer_operation.worker_loop_lost"]
        assert recovery.watchdog.reasons == [RecoveryReason.NORMAL_SHUTDOWN]
        assert recovery.watchdog.signals == []
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["return", "exception", "cancel", "pending_cancel"])
@pytest.mark.parametrize("stop_before_callback", [True, False])
async def test_poll_loop_loss_during_drain_is_reported(tmp_path, monkeypatch, end: str, stop_before_callback: bool) -> None:
    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    worker = _worker(app, authority)
    recovery = worker._process_recovery
    ending = asyncio.Event()

    async def unexpected_loop() -> None:
        recovery.instance_draining.set()
        # Wake the test before asyncio queues the task completion callback.
        ending.set()
        if end == "exception":
            raise RuntimeError("poll failed") from ValueError("private cause")
        if end == "cancel":
            raise asyncio.CancelledError
        if end == "pending_cancel":
            await asyncio.Event().wait()

    monkeypatch.setattr(worker, "_loop", unexpected_loop)
    try:
        with capture_logs() as logs:
            worker.start()
            await ending.wait()
            assert worker._loop_task is not None
            if end == "pending_cancel":
                assert worker._loop_task.cancel()
            else:
                assert worker._loop_task.done()
            if not stop_before_callback:
                await asyncio.sleep(0)
            await worker.stop()
            await recovery.join_escalation()
        lost = [entry for entry in logs if entry["event"] == "composer_operation.worker_loop_lost"]
        assert len(lost) == 1
        if end == "exception":
            assert (lost[0]["exc_class"], lost[0]["cause_class"]) == ("RuntimeError", "ValueError")
        if end in ("cancel", "pending_cancel"):
            assert lost[0]["exc_class"] == "CancelledError"
        assert recovery.watchdog.reasons == [RecoveryReason.REQUIRED_WORKER_LOST]
        assert recovery.watchdog.signals
    finally:
        engine.dispose()


async def _stop_poll_loop(worker: ComposerAsyncWorker, engine: Engine) -> None:
    """Stop the worker and join its tasks before the engine goes away.

    ``stop`` waits only the configured drain. A scan or claim still running in
    its worker thread after that stays owned by the loop or job task, by design.
    """
    await worker.stop()
    assert worker._loop_task is not None
    await asyncio.wait({worker._loop_task, *worker._jobs.values()}, timeout=30.0)
    worker.assert_shutdown_complete()
    engine.dispose()


async def _poll_loop_with_claim_failures(
    tmp_path,
    monkeypatch,
    failures: list[BaseException | None],
    *,
    scan_interval_seconds: float = 0.01,
    queued_reap_failures: list[BaseException] | None = None,
):
    """Start a worker whose first ``len(failures)`` claim scans raise, in order (``None`` scans normally).

    ``queued_reap_failures`` likewise raise from the first expired-queued
    reap reads. Returns the admitted record, the worker, its watchdog, the
    authority and the engine, plus the monotonic start time of each claim
    scan attempted.
    """
    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    record = await _admit(app, service, authority, operation_id=str(uuid4()))
    worker = _worker(app, authority, scan_interval_seconds=scan_interval_seconds)
    actual_claim_next = authority.claim_next
    scans: list[float] = []
    pending = list(failures)

    def claim_next(*, limit: int):
        scans.append(time.monotonic())
        failure = pending.pop(0) if pending else None
        if failure is not None:
            raise failure
        return actual_claim_next(limit=limit)

    monkeypatch.setattr(authority, "claim_next", claim_next)
    if queued_reap_failures is not None:
        actual_list_expired_queued = authority.list_expired_queued
        pending_reap = queued_reap_failures

        def list_expired_queued(*, limit: int):
            if pending_reap:
                raise pending_reap.pop(0)
            return actual_list_expired_queued(limit=limit)

        monkeypatch.setattr(authority, "list_expired_queued", list_expired_queued)
    worker.start()
    return record, worker, worker._process_recovery.watchdog, authority, engine, scans


async def _until(predicate, *, seconds: float = 60.0) -> bool:
    # A machine that stands still must not use up the wait: one look counts for a
    # fortieth of it at most, so the worker gets its turns before the wait ends.
    loop = asyncio.get_running_loop()
    left = seconds
    before = loop.time()
    while not predicate():
        if left <= 0:
            return False
        await asyncio.sleep(0.01)
        now = loop.time()
        left -= min(now - before, seconds / 40)
        before = now
    return True


@pytest.mark.asyncio
async def test_a_wait_outlasts_a_machine_that_stands_still() -> None:
    looks = 0

    def third_look() -> bool:
        nonlocal looks
        looks += 1
        if looks == 1:
            time.sleep(0.2)
        return looks == 3

    assert await _until(third_look, seconds=0.1)
    assert not await _until(lambda: False, seconds=0.1)


@pytest.mark.asyncio
async def test_poll_loop_survives_one_transient_claim_error(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, worker, watchdog, authority, engine, scans = await _poll_loop_with_claim_failures(
        tmp_path, monkeypatch, [_transient_claim_error()]
    )
    try:

        def completed() -> bool:
            current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
            return current is not None and current.status == "completed"

        settled = await _until(lambda: completed() or worker._loop_task.done())
        assert not worker._loop_task.done(), f"one transient claim error ended the poll loop; recovery reasons {watchdog.reasons}"
        assert settled and completed(), "the admitted job must still run after the transient error"
        assert len(scans) >= 2
        assert watchdog.reasons == [] and watchdog.signals == []
    finally:
        await _stop_poll_loop(worker, engine)


async def _assert_poll_loop_escalates(tmp_path, monkeypatch, failures: list[BaseException]) -> int:
    _record, worker, watchdog, _authority, engine, scans = await _poll_loop_with_claim_failures(tmp_path, monkeypatch, failures)
    try:
        assert await _until(lambda: worker._loop_task.done()), "the poll loop must end"
        assert type(worker._loop_task.exception()) is type(failures[-1])
        assert await _until(lambda: bool(watchdog.signals))
        assert watchdog.reasons == [RecoveryReason.REQUIRED_WORKER_LOST]
        return len(scans)
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_poll_loop_escalates_at_the_consecutive_transient_cap(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Five in a row: the bound shared with session-lease renewal, membership
    # and the orphan sweeper.
    scans = await _assert_poll_loop_escalates(tmp_path, monkeypatch, [_transient_claim_error() for _ in range(5)])
    assert scans == 5


@pytest.mark.asyncio
async def test_poll_loop_escalates_on_one_non_transient_claim_error(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    scans = await _assert_poll_loop_escalates(tmp_path, monkeypatch, [RuntimeError("claim defect")])
    assert scans == 1


@pytest.mark.asyncio
async def test_poll_loop_bound_counts_only_consecutive_transient_errors(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Eight transient errors, never five in a row: one good scan between two
    # runs of four resets the count, so the loop keeps running.
    failures: list[BaseException | None] = [_transient_claim_error() for _ in range(4)]
    failures += [None, *(_transient_claim_error() for _ in range(4))]
    record, worker, watchdog, authority, engine, scans = await _poll_loop_with_claim_failures(tmp_path, monkeypatch, failures)
    try:

        def completed() -> bool:
            current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
            return current is not None and current.status == "completed"

        assert await _until(lambda: len(scans) > len(failures) or worker._loop_task.done())
        assert not worker._loop_task.done(), f"non-consecutive transient errors ended the poll loop; recovery reasons {watchdog.reasons}"
        assert await _until(completed), "the admitted job must still run"
        assert watchdog.reasons == [] and watchdog.signals == []
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_poll_loop_does_not_count_a_scan_that_found_no_free_worker(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A full worker pool says nothing about the store: nothing was submitted.
    # Twice the bound of such scans in a row, and between them four transient
    # errors that do count: the loop keeps running and the job still runs.
    from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError

    failures: list[BaseException | None] = [AsyncWorkerAdmissionTimeoutError("no free worker") for _ in range(5)]
    failures += [_transient_claim_error() for _ in range(4)]
    failures += [AsyncWorkerAdmissionTimeoutError("no free worker") for _ in range(5)]
    record, worker, watchdog, authority, engine, scans = await _poll_loop_with_claim_failures(tmp_path, monkeypatch, failures)
    try:

        def completed() -> bool:
            current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
            return current is not None and current.status == "completed"

        assert await _until(lambda: len(scans) > len(failures) or worker._loop_task.done())
        assert not worker._loop_task.done(), f"the poll loop counted scans that found no free worker; recovery reasons {watchdog.reasons}"
        assert await _until(completed), "the admitted job must still run"
        assert watchdog.reasons == [] and watchdog.signals == []
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_poll_loop_still_counts_transient_errors_around_a_scan_that_found_no_free_worker(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A scan that found no free worker neither counts nor starts the count again.
    from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError

    failures: list[BaseException] = [_transient_claim_error() for _ in range(3)]
    failures += [AsyncWorkerAdmissionTimeoutError("no free worker")]
    failures += [_transient_claim_error() for _ in range(2)]
    scans = await _assert_poll_loop_escalates(tmp_path, monkeypatch, failures)
    assert scans == 6


def _poll_reports(logs: list[dict[str, object]]) -> list[tuple[object, object, object]]:
    """Every line of the poll loop about a store that gives no answer: event, level, how many scans."""
    return [
        (entry["event"], entry["log_level"], entry["unanswered_scans"])
        for entry in logs
        if entry["event"] in {"composer_operation.worker_poll_unanswered", "composer_operation.worker_poll_answers_again"}
    ]


@pytest.mark.asyncio
async def test_poll_loop_waits_out_a_store_that_gives_no_answer(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # More than twice the bound of scans in a row find the store busy: the loop
    # keeps scanning, says so once, and the job still runs when the store answers.
    failures: list[BaseException | None] = [sqlite_driver_error(tmp_path, "busy") for _ in range(12)]
    with capture_logs() as logs:
        record, worker, watchdog, authority, engine, scans = await _poll_loop_with_claim_failures(tmp_path, monkeypatch, failures)
        try:

            def completed() -> bool:
                current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
                return current is not None and current.status == "completed"

            assert await _until(lambda: len(scans) > len(failures) or worker._loop_task.done())
            assert not worker._loop_task.done(), f"a store that gave no answer ended the poll loop; recovery reasons {watchdog.reasons}"
            assert await _until(completed), "the admitted job must still run"
            assert watchdog.reasons == [] and watchdog.signals == []
        finally:
            await _stop_poll_loop(worker, engine)
    assert _poll_reports(logs) == [
        ("composer_operation.worker_poll_unanswered", "error", 1),
        ("composer_operation.worker_poll_answers_again", "info", 12),
    ]
    assert not [entry for entry in logs if entry["event"] == "composer_operation.worker_loop_lost"]


@pytest.mark.asyncio
async def test_poll_loop_reports_a_store_without_an_answer_again_after_its_interval(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_module, "_POLL_UNANSWERED_REPORT_SECONDS", 0.1)
    failures: list[BaseException | None] = [sqlite_driver_error(tmp_path, "busy") for _ in range(30)]
    with capture_logs() as logs:
        _record, worker, _watchdog, _authority, engine, scans = await _poll_loop_with_claim_failures(tmp_path, monkeypatch, failures)
        try:
            assert await _until(lambda: len(scans) > len(failures) or worker._loop_task.done())
            assert not worker._loop_task.done()
        finally:
            await _stop_poll_loop(worker, engine)
    lasted = scans[len(failures)] - scans[0]
    loud = [report for report in _poll_reports(logs) if report[0] == "composer_operation.worker_poll_unanswered"]
    assert loud[0][2] == 1
    # The first line, and one more for each report interval that passed.
    assert 2 <= len(loud) <= 1 + int(lasted / 0.1) + 1, (lasted, loud)
    assert len(loud) < len(failures)


@pytest.mark.asyncio
async def test_poll_retries_postgres_read_only_but_propagates_other_internal_errors(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.sessions.engine import create_session_engine

    postgres = create_session_engine("postgresql+psycopg://")
    errors = postgres.dialect.loaded_dbapi.errors
    classify = worker_module.store_refuses_writes
    # The fixture uses SQLite for its queue. Classify only the injected driver errors with their own dialect.
    monkeypatch.setattr(worker_module, "store_refuses_writes", lambda exc, engine: classify(exc, postgres))

    def unexpected(exc, engine):
        raise AssertionError("An InternalError cannot be an unanswered scan")

    monkeypatch.setattr(worker_module, "store_gave_no_answer", unexpected)
    try:
        refused = InternalError(None, None, errors.ReadOnlySqlTransaction())
        damage = InternalError(None, None, errors.DataCorrupted())
        with capture_logs() as logs:
            assert await _assert_poll_loop_escalates(tmp_path, monkeypatch, [refused, damage]) == 2
        assert [e["event"] for e in logs if e["event"] == "composer_operation.worker_poll_write_refused"] == [
            "composer_operation.worker_poll_write_refused"
        ]
    finally:
        postgres.dispose()


@pytest.mark.asyncio
async def test_poll_loop_still_ends_at_five_missing_tables(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    scans = await _assert_poll_loop_escalates(tmp_path, monkeypatch, [sqlite_driver_error(tmp_path, "missing table") for _ in range(5)])
    assert scans == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["acquire", "own_lapsed"])
async def test_only_a_custody_free_poll_waits_out_a_read_only_store(tmp_path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    async with asyncio.timeout(60):
        failures: list[BaseException | None] = [sqlite_driver_error(tmp_path, "read-only") for _ in range(8)]
        with capture_logs() as logs:
            record, worker, watchdog, authority, engine, scans = await _poll_loop_with_claim_failures(tmp_path, monkeypatch, failures)
            try:

                def completed() -> bool:
                    current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
                    return current is not None and current.status == "completed"

                assert await _until(lambda: worker._loop_task.done() or completed(), seconds=60)
                assert len(scans) > len(failures) and completed()
                assert not worker._loop_task.done() and not watchdog.signals and not watchdog.reasons
            finally:
                await _stop_poll_loop(worker, engine)
        assert len([entry for entry in logs if entry["event"] == "composer_operation.worker_poll_write_refused"]) == 1

        owned = tmp_path / "owned"
        owned.mkdir()
        worker, watchdog, engine, raised, _, _ = await _poll_loop_reaping_one_lease(
            owned, monkeypatch, fault=fault, error=sqlite_driver_error(owned, "read-only")
        )
        try:
            assert await _until(lambda: bool(watchdog.signals), seconds=60)
            failure = worker._loop_task.exception()
            assert type(failure) is worker_module.ComposerReapCustodyUnknown
            assert failure.__cause__ is raised
            assert watchdog.reasons == [RecoveryReason.REQUIRED_WORKER_LOST]
        finally:
            await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_poll_loop_counts_answered_faults_around_scans_without_an_answer(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A scan without an answer neither counts towards the five nor starts the count again.
    failures: list[BaseException] = [sqlite_driver_error(tmp_path, "missing table") for _ in range(4)]
    failures += [sqlite_driver_error(tmp_path, "busy") for _ in range(3)]
    failures += [sqlite_driver_error(tmp_path, "missing table")]
    scans = await _assert_poll_loop_escalates(tmp_path, monkeypatch, failures)
    assert scans == 8


@pytest.mark.asyncio
async def test_poll_loop_does_not_count_scans_without_an_answer_between_answered_faults(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Four answered faults, then six scans without an answer: never five that count.
    failures: list[BaseException | None] = [sqlite_driver_error(tmp_path, "missing table") for _ in range(4)]
    failures += [sqlite_driver_error(tmp_path, "busy") for _ in range(6)]
    _record, worker, watchdog, _authority, engine, scans = await _poll_loop_with_claim_failures(tmp_path, monkeypatch, failures)
    try:
        assert await _until(lambda: len(scans) > len(failures) or worker._loop_task.done())
        assert not worker._loop_task.done(), f"scans without an answer were counted; recovery reasons {watchdog.reasons}"
        assert watchdog.reasons == [] and watchdog.signals == []
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
@pytest.mark.parametrize("never_sent", [PoolTimeoutError, DisconnectionError])
async def test_poll_loop_waits_out_a_scan_whose_statement_was_never_sent(
    tmp_path, monkeypatch: pytest.MonkeyPatch, never_sent: type[Exception]
) -> None:
    failures: list[BaseException | None] = [never_sent("no connection") for _ in range(7)]
    _record, worker, watchdog, _authority, engine, scans = await _poll_loop_with_claim_failures(tmp_path, monkeypatch, failures)
    try:
        assert await _until(lambda: len(scans) > len(failures) or worker._loop_task.done())
        assert not worker._loop_task.done(), f"a scan that was never sent ended the poll loop; recovery reasons {watchdog.reasons}"
        assert watchdog.reasons == [] and watchdog.signals == []
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_poll_loop_still_ends_at_the_first_error_of_the_call_itself(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # By its class alone this can be a fault of the call; only the driver's word that the connection ended makes it wait.
    scans = await _assert_poll_loop_escalates(
        tmp_path, monkeypatch, [InterfaceError("SELECT 1", {}, Exception("a fault of the call"), connection_invalidated=False)]
    )
    assert scans == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ("acquire", "own_lapsed"))
@pytest.mark.parametrize("error", ["busy", "pool timeout"])
async def test_poll_loop_ends_on_a_store_without_an_answer_inside_a_reap_lease(
    tmp_path, monkeypatch: pytest.MonkeyPatch, fault: str, error: str
) -> None:
    # Inside a reap's custody nobody knows what was written: no answer there is not waited out.
    unanswered = sqlite_driver_error(tmp_path, "busy") if error == "busy" else PoolTimeoutError("no connection came free")
    worker, watchdog, engine, raised, _authority, _record = await _poll_loop_reaping_one_lease(
        tmp_path, monkeypatch, fault=fault, error=unanswered
    )
    try:
        assert await _until(lambda: worker._loop_task.done()), "no answer inside a reap lease must end the poll loop"
        failure = worker._loop_task.exception()
        assert type(failure) is worker_module.ComposerReapCustodyUnknown
        assert failure.__cause__ is raised
        assert await _until(lambda: bool(watchdog.signals))
        assert watchdog.reasons == [RecoveryReason.REQUIRED_WORKER_LOST]
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_poll_loop_waits_a_full_interval_after_a_failed_scan_despite_new_work(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # New submissions set the worker's wake; after a failed scan the loop must
    # still wait its whole scan interval, or a burst of submissions would spend
    # the consecutive bound in a moment.
    interval = 0.25
    _record, worker, _watchdog, _authority, engine, scans = await _poll_loop_with_claim_failures(
        tmp_path, monkeypatch, [_transient_claim_error(), _transient_claim_error()], scan_interval_seconds=interval
    )
    try:
        while len(scans) < 3 and not worker._loop_task.done():
            worker.notify_work()
            await asyncio.sleep(0.005)
        assert not worker._loop_task.done()
        gaps = [later - earlier for earlier, later in pairwise(scans[:3])]
        assert all(gap >= 0.9 * interval for gap in gaps), gaps
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_poll_loop_waits_a_full_interval_after_a_scan_without_an_answer_despite_new_work(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A store that is away stays away for a while: new submissions must not
    # make the loop ask it again and again within one interval.
    interval = 0.25
    unanswered: list[BaseException | None] = [sqlite_driver_error(tmp_path, "busy") for _ in range(2)]
    _record, worker, _watchdog, _authority, engine, scans = await _poll_loop_with_claim_failures(
        tmp_path, monkeypatch, unanswered, scan_interval_seconds=interval
    )
    try:
        while len(scans) < 3 and not worker._loop_task.done():
            worker.notify_work()
            await asyncio.sleep(0.005)
        assert not worker._loop_task.done()
        gaps = [later - earlier for earlier, later in pairwise(scans[:3])]
        assert all(gap >= 0.9 * interval for gap in gaps), gaps
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_a_stop_ends_the_wait_for_a_store_without_an_answer_at_once(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The loop waits a long interval after its first scan got no answer; a stop does not wait that interval out.
    interval = 20.0
    unanswered: list[BaseException | None] = [sqlite_driver_error(tmp_path, "busy") for _ in range(3)]
    _record, worker, watchdog, _authority, engine, scans = await _poll_loop_with_claim_failures(
        tmp_path, monkeypatch, unanswered, scan_interval_seconds=interval
    )
    assert await _until(lambda: len(scans) == 1)
    await asyncio.sleep(0.05)
    stop_started = time.monotonic()
    await _stop_poll_loop(worker, engine)
    assert time.monotonic() - stop_started < interval / 2
    assert len(scans) == 1, "the stopped loop must not ask the store again"
    assert watchdog.reasons == [] and watchdog.signals == []


@pytest.mark.asyncio
async def test_poll_loop_waits_a_full_interval_after_a_scan_that_found_no_free_worker_despite_new_work(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A pool that is full stays full for a while: new submissions must not make
    # the loop scan it again and again within one interval.
    from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError

    interval = 0.25
    no_worker: list[BaseException | None] = [AsyncWorkerAdmissionTimeoutError("no free worker") for _ in range(2)]
    _record, worker, _watchdog, _authority, engine, scans = await _poll_loop_with_claim_failures(
        tmp_path, monkeypatch, no_worker, scan_interval_seconds=interval
    )
    try:
        while len(scans) < 3 and not worker._loop_task.done():
            worker.notify_work()
            await asyncio.sleep(0.005)
        assert not worker._loop_task.done()
        gaps = [later - earlier for earlier, later in pairwise(scans[:3])]
        assert all(gap >= 0.9 * interval for gap in gaps), gaps
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_a_queued_turn_in_a_session_whose_lease_record_cannot_be_read_ends_at_once_with_the_damage(tmp_path) -> None:
    """Nobody holds that session, so the turn is not left to be claimed again at every scan. Every other session's turn goes on."""
    from elspeth.web.sessions.protocol import DAMAGED_SESSION_DETAIL
    from tests.unit.web.coordination.test_ended_run_leases import damage_the_record

    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    record = await _admit(app, service, authority, operation_id=str(uuid4()))
    other = await _admit(app, service, authority, operation_id=str(uuid4()))
    damage_the_record(engine, str(record.session_id))
    claims: list[str] = []
    actual_claim = authority.claim_next

    def counted_claim(*, limit):
        claimed = actual_claim(limit=limit)
        claims.extend(claim.operation_id for claim in claimed)
        return claimed

    authority.claim_next = counted_claim
    worker = _worker(app, authority)
    worker.start()

    def settled(admitted):
        return authority.get_for_turn(session_id=admitted.session_id, operation_id=admitted.operation_id)

    watchdog = worker._process_recovery.watchdog
    try:
        with capture_logs() as logs:
            assert await _until(lambda: settled(record).status != "queued" and settled(other).status not in ("queued", "running"))
            ended, beside = settled(record), settled(other)
            assert (ended.status, ended.started_at) == ("failed", None)
            assert ended.result_json is not None and DAMAGED_SESSION_DETAIL in ended.result_json
            assert beside.status == "completed"
            # Scans go on, and the turn is not claimed a second time.
            await asyncio.sleep(0.2)
        assert claims.count(record.operation_id) == 1
        assert not worker._loop_task.done() and watchdog.reasons == [] and watchdog.signals == []
        assert [
            (entry["log_level"], entry["session_id"], entry["error_type"])
            for entry in logs
            if entry["event"] == "session_operation.lease_record_damaged"
        ] == [("warning", str(record.session_id), "ValueError")]
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_a_turn_whose_sessions_lease_record_is_damaged_under_it_fails_alone_and_the_worker_goes_on(tmp_path) -> None:
    """The damage comes after the turn's start: that turn fails as with any other error, and neither the worker nor the server ends."""
    from tests.unit.web.coordination.test_ended_run_leases import damage_the_record

    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    first = await _admit(app, service, authority, operation_id=str(uuid4()))
    second = await _admit(app, service, authority, operation_id=str(uuid4()))
    damaged_under: list[str] = []

    class _DamagedUnderItsTurn(_BudgetedComposer):
        async def compose(self, *args, session_id=None, **kwargs):
            if session_id == str(first.session_id):
                damage_the_record(engine, session_id)
                damaged_under.append(session_id)
            return await super().compose(*args, session_id=session_id, **kwargs)

    app.state.composer_service = _DamagedUnderItsTurn()
    worker = _worker(app, authority)
    watchdog = worker._process_recovery.watchdog

    def status(admitted) -> str:
        return authority.get(session_id=admitted.session_id, operation_id=admitted.operation_id).status

    with capture_logs() as logs:
        worker.start()
        try:
            assert await _until(lambda: (status(first) == "failed" and status(second) == "completed") or worker._loop_task.done())
            assert damaged_under == [str(first.session_id)]
            assert (status(first), status(second)) == ("failed", "completed")
            # The next session's turn is served by the same worker.
            third = await _admit(app, service, authority, operation_id=str(uuid4()))
            assert await _until(lambda: status(third) == "completed" or worker._loop_task.done())
            assert not worker._loop_task.done() and watchdog.reasons == [] and watchdog.signals == []
            assert not worker._instance_draining.is_set()
        finally:
            await _stop_poll_loop(worker, engine)
    unsettled = [entry for entry in logs if entry["event"] == "composer_operation.owner_unsettled"]
    assert [(entry["session_id"], entry["exc_class"]) for entry in unsettled] == [
        (str(first.session_id), SessionOperationRecordDamagedError.__name__)
    ]
    assert [entry["session_id"] for entry in logs if entry["event"] == "session_operation.lease_record_damaged"] == [str(first.session_id)]


async def _a_started_turn(app, service, authority, *, another_server: ComposerAsyncOperationAuthority | None = None):
    """A turn that has started under its session's lease, and that lease's context; claimed and started by ``another_server`` if given."""
    record = await _admit(app, service, authority, operation_id=str(uuid4()))
    (claim,) = (another_server or authority).claim_next(limit=1)
    assert claim.operation_id == record.operation_id
    context = service.session_operation_authority.start_composer_async_operation(
        claim,
        owner_instance_id=_ANOTHER_SERVER if another_server is not None else service.session_operation_owner_instance_id,
        lease_seconds=30,
        auth_provider_type=app.state.settings.auth_provider,
    )
    return record, context


_ANOTHER_SERVER = "another-server"


async def _a_started_turn_whose_lease_ran_out(app, service, engine, authority, *, started_by_another_server: bool = False):
    """A turn that started under its session's lease in a process that has ended since: the lease ran out unreleased."""
    another = (
        ComposerAsyncOperationAuthority(engine, owner_instance_id=_ANOTHER_SERVER, claim_lease_seconds=30)
        if started_by_another_server
        else None
    )
    record, _context = await _a_started_turn(app, service, authority, another_server=another)
    with engine.begin() as connection:
        connection.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == str(record.session_id))
            .values(lease_expires_at=datetime.now(UTC) - timedelta(hours=1))
        )
    return record


# What is stored in the lease row of one started turn's session. The reaper meets it when it takes that session's lease
# to settle the turn.
_DAMAGED_LEASE_UNDER_A_STARTED_TURN = {
    "a deadline that is a number": "lease_expires_at = 5",
    "a token that is no UTF-8": "lease_token = CAST(X'fd' AS TEXT)",
    "an epoch that is a text": "operation_epoch = 'seven'",
}


def _damage_the_lease_row(engine: Engine, record, damage: str) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"UPDATE session_operation_fences SET {_DAMAGED_LEASE_UNDER_A_STARTED_TURN[damage]} WHERE session_id = ?",
            (str(record.session_id),),
        )


async def _damaged_started_turns_and_a_sound_one(tmp_path, damage: str, *, damaged_turns: int = 2, started_by_another_server: bool = False):
    """The damaged ones are the older. Two of them fill the reaper's whole scan."""
    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    damaged = [
        await _a_started_turn_whose_lease_ran_out(app, service, engine, authority, started_by_another_server=started_by_another_server)
        for _ in range(damaged_turns)
    ]
    sound = await _a_started_turn_whose_lease_ran_out(app, service, engine, authority, started_by_another_server=started_by_another_server)
    for record in damaged:
        _damage_the_lease_row(engine, record, damage)
    return app, engine, authority, damaged, sound


def _stored_under(engine: Engine, record) -> tuple[object, ...]:
    """The turn's status and its session's lease row, each value by its storage class and bytes."""
    lease = ("operation_id", "lease_token", "operation_kind", "owner_instance_id", "operation_epoch", "lease_expires_at", "released_at")
    as_stored = ", ".join(f"typeof({column}), hex(CAST({column} AS BLOB))" for column in lease)
    with engine.connect() as connection:
        job = connection.exec_driver_sql(
            "SELECT status, settled_at FROM composer_async_operations WHERE session_id = ? AND operation_id = ?",
            (str(record.session_id), record.operation_id),
        ).one()
        row = connection.exec_driver_sql(
            f"SELECT {as_stored} FROM session_operation_fences WHERE session_id = ?", (str(record.session_id),)
        ).one()
    return (*job, *row)


def _set_aside(logs: list[dict[str, object]]) -> list[tuple[object, object, object, object]]:
    return sorted(
        (entry["log_level"], entry["session_id"], entry["operation_id"], entry["exc_class"])
        for entry in logs
        if entry["event"] == "composer_operation.stored_row_set_aside"
    )


def _each_set_aside_once(damaged: list, cause: str) -> list[tuple[object, object, object, object]]:
    return sorted(("error", str(record.session_id), record.operation_id, cause) for record in damaged)


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(_DAMAGED_LEASE_UNDER_A_STARTED_TURN))
async def test_the_reaper_leaves_a_turn_whose_sessions_lease_record_is_damaged_and_settles_the_others(tmp_path, damage: str) -> None:
    """The server calls the reaper once before it serves: one session's damage must not keep it from starting."""
    app, engine, authority, damaged, sound = await _damaged_started_turns_and_a_sound_one(tmp_path, damage)
    try:
        stored = [_stored_under(engine, record) for record in damaged]
        worker = _worker(app, authority)
        with capture_logs() as logs:
            # The two damaged turns fill the first scan; the sound one is reached by the next, and then nothing is left to do.
            assert [await worker.reap_once() for _ in range(3)] == [0, 1, 0]
        settled = authority.get(session_id=sound.session_id, operation_id=sound.operation_id)
        assert settled is not None and settled.status == "failed"
        assert [_stored_under(engine, record) for record in damaged] == stored
        assert _set_aside(logs) == _each_set_aside_once(damaged, "SessionOperationRecordDamagedError")
        watchdog = worker._process_recovery.watchdog
        assert watchdog.reasons == [] and watchdog.signals == []
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(_DAMAGED_LEASE_UNDER_A_STARTED_TURN))
async def test_the_reaper_leaves_a_damaged_turn_that_another_server_started_and_settles_the_others(tmp_path, damage: str) -> None:
    """None of this server's own settlements applies to such a turn. It is left where its session's lease is taken, and not in silence."""
    app, engine, authority, damaged, sound = await _damaged_started_turns_and_a_sound_one(tmp_path, damage, started_by_another_server=True)
    try:
        assert {record.claim_owner_instance_id for record in (*damaged, sound)} == {None}
        claimed_by = {
            authority.get(session_id=record.session_id, operation_id=record.operation_id).claim_owner_instance_id
            for record in (*damaged, sound)
        }
        assert claimed_by == {_ANOTHER_SERVER}
        stored = [_stored_under(engine, record) for record in damaged]
        worker = _worker(app, authority)
        with capture_logs() as logs:
            assert [await worker.reap_once() for _ in range(3)] == [0, 1, 0]
        assert authority.get(session_id=sound.session_id, operation_id=sound.operation_id).status == "failed"
        assert [_stored_under(engine, record) for record in damaged] == stored
        assert _set_aside(logs) == _each_set_aside_once(damaged, "SessionOperationRecordDamagedError")
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_more_damaged_turns_than_one_scan_takes_do_not_keep_the_reaper_from_a_sound_one(tmp_path) -> None:
    """Five damaged turns, all older, against a scan of two: each scan sets aside what it met, so the third reaches the sound turn."""
    app, engine, authority, damaged, sound = await _damaged_started_turns_and_a_sound_one(
        tmp_path, "an epoch that is a text", damaged_turns=5
    )
    try:
        worker = _worker(app, authority)
        assert worker._concurrency == 2
        with capture_logs() as logs:
            assert [await worker.reap_once() for _ in range(4)] == [0, 0, 1, 0]
        assert authority.get(session_id=sound.session_id, operation_id=sound.operation_id).status == "failed"
        assert _set_aside(logs) == _each_set_aside_once(damaged, "SessionOperationRecordDamagedError")
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(_DAMAGED_LEASE_UNDER_A_STARTED_TURN))
async def test_the_poll_loop_goes_on_past_a_turn_whose_sessions_lease_record_is_damaged(tmp_path, damage: str) -> None:
    """A later pass of the running server: the damaged turns are left, every other turn is settled or served, nothing asks for a stop."""
    app, engine, authority, damaged, sound = await _damaged_started_turns_and_a_sound_one(tmp_path, damage)
    service = app.state.session_service
    worker = _worker(app, authority)
    watchdog = worker._process_recovery.watchdog

    def status(record) -> str:
        return authority.get(session_id=record.session_id, operation_id=record.operation_id).status

    with capture_logs() as logs:
        worker.start()
        try:
            assert await _until(lambda: status(sound) == "failed" or worker._loop_task.done())
            assert not worker._loop_task.done(), f"one damaged turn ended the poll loop: {worker._loop_task.exception()!r}"
            new = await _admit(app, service, authority, operation_id=str(uuid4()))
            assert await _until(lambda: status(new) == "completed" or worker._loop_task.done())
            assert not worker._loop_task.done() and watchdog.reasons == [] and watchdog.signals == []
            assert [status(record) for record in damaged] == ["running", "running"]
        finally:
            await _stop_poll_loop(worker, engine)
    assert _set_aside(logs) == _each_set_aside_once(damaged, "SessionOperationRecordDamagedError")


@pytest.mark.asyncio
@pytest.mark.parametrize("met", ["damage", "a damaged lease record", "no answer"])
@pytest.mark.parametrize("settlement", ["settle_unstarted", "settle_lost", "settle_own_lapsed", "settle_lost_inactive_session"])
async def test_the_reaper_leaves_a_turn_whose_settlement_finds_damage_and_no_other(
    tmp_path, monkeypatch, settlement: str, met: str
) -> None:
    """Each of the reaper's four settlements; the error is planted, because on SQLite no stored state reaches these lines.

    Damage of the turn's own state, or of its session's lease record, is left
    with its turn and the pass goes on. A statement that got no answer says
    nothing about the turn: it ends the pass as before, and nothing is set
    aside.
    """
    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    try:
        if settlement == "settle_unstarted":
            damaged = await _admit(app, service, authority, operation_id=str(uuid4()), deadline_seconds=0.01)
            sound = await _admit(app, service, authority, operation_id=str(uuid4()), deadline_seconds=0.01)
            for _ in range(50):
                _current, now = authority.get_with_database_now(session_id=sound.session_id, operation_id=sound.operation_id)
                if now >= sound.deadline_at:
                    break
                await asyncio.sleep(0.05)
        else:
            damaged = await _a_started_turn_whose_lease_ran_out(app, service, engine, authority)
            sound = await _a_started_turn_whose_lease_ran_out(app, service, engine, authority)
        planted = {
            "damage": AuditIntegrityError("planted: this turn's stored state is damaged"),
            "a damaged lease record": SessionOperationRecordDamagedError(session_id=str(damaged.session_id), error_type="TypeError"),
            "no answer": _transient_claim_error(),
        }[met]
        actual = {
            "settle_unstarted": authority.settle_unstarted,
            "settle_lost": authority.settle_lost,
            "settle_own_lapsed": authority.settle_own_lapsed,
            "settle_lost_inactive_session": authority.settle_lost_inactive_session,
        }[settlement]

        def settle(*given, operation_id, **named):
            if operation_id == damaged.operation_id:
                raise planted
            return actual(*given, operation_id=operation_id, **named)

        monkeypatch.setattr(authority, settlement, settle)
        lease_authority = service.session_operation_authority
        acquire = lease_authority.acquire

        def refused_for_the_damaged_turn(**given):
            # The way into the two settlements that follow a refused lease.
            if given["session_id"] == damaged.session_id:
                if settlement == "settle_own_lapsed":
                    raise SessionOperationConflictError()
                raise SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)
            return acquire(**given)

        if settlement in ("settle_own_lapsed", "settle_lost_inactive_session"):
            monkeypatch.setattr(lease_authority, "acquire", refused_for_the_damaged_turn)
        worker = _worker(app, authority)

        def status(record) -> str:
            return authority.get(session_id=record.session_id, operation_id=record.operation_id).status

        left_as = "queued" if settlement == "settle_unstarted" else "running"
        with capture_logs() as logs:
            if met != "no answer":
                assert [await worker.reap_once() for _ in range(2)] == [1, 0]
                assert (status(sound), status(damaged)) == ("failed", left_as)
                assert _set_aside(logs) == _each_set_aside_once([damaged], type(planted).__name__)
            else:
                with pytest.raises((OperationalError, worker_module.ComposerReapCustodyUnknown)) as raised:
                    await worker.reap_once()
                assert planted in (raised.value, raised.value.__cause__)
                assert status(damaged) == left_as
                assert _set_aside(logs) == []
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(_DAMAGED_LEASE_UNDER_A_STARTED_TURN))
async def test_a_recovery_settlement_reads_a_damaged_lease_record_as_that_records_damage(tmp_path, damage: str) -> None:
    """The settlement's own read of the lease row, with no acquire before it: typed as the lease's own read types it."""
    from elspeth.web.sessions.composer_operation_errors import worker_lost_error

    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    try:
        record = await _a_started_turn_whose_lease_ran_out(app, service, engine, authority)
        _damage_the_lease_row(engine, record, damage)
        stored = _stored_under(engine, record)
        with pytest.raises(SessionOperationRecordDamagedError) as raised:
            authority.settle_own_lapsed(
                session_id=record.session_id,
                operation_id=record.operation_id,
                owner_instance_id=service.session_operation_owner_instance_id,
                failure=worker_lost_error(request_id=None),
                release_lapsed_fence=True,
            )
        assert raised.value.session_id == str(record.session_id)
        assert _stored_under(engine, record) == stored
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(_DAMAGED_LEASE_UNDER_A_STARTED_TURN))
async def test_a_turns_proposal_binding_reads_a_damaged_lease_record_as_that_records_damage(tmp_path, damage: str) -> None:
    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    try:
        record, context = await _a_started_turn(app, service, authority)
        _damage_the_lease_row(engine, record, damage)
        with engine.connect() as connection, pytest.raises(SessionOperationRecordDamagedError) as raised:
            derive_proposal_composer_binding_on_connection(connection, context, user_message_id=None, actor="composer-web:user:alice")
        assert raised.value.session_id == str(record.session_id)
    finally:
        engine.dispose()


async def _poll_loop_reaping_one_lease(tmp_path, monkeypatch, *, fault: str, error: Exception | None = None):
    """Start a worker whose first reap finds one expired running job and fails on it.

    ``fault`` is ``"acquire"`` (the lease's acquire SQL raises),
    ``"release"`` (the settle succeeds and the lease's release SQL raises),
    ``"own_lapsed"`` (the lease is refused, the job is this instance's, and
    settle_own_lapsed raises) or ``"own_lapsed_committed"`` (as
    ``"own_lapsed"``, but a real terminal write for the job commits first).
    Returns the worker, its watchdog, the engine, the raised error, the
    composer authority and the admitted record.
    """
    app, service, engine, _composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    record = await _admit(app, service, authority, operation_id=str(uuid4()))
    worker = _worker(app, authority)
    error = _transient_claim_error() if error is None else error
    own = fault in ("own_lapsed", "own_lapsed_committed")
    listed = record
    if own:
        # The listing reports this instance as the job's claim owner. This is
        # the queued claimed shape (token, owner, expiry, first attempt), not
        # the running shape list_expired_running returns: the reap routing
        # reads only the claim owner and request id. The committed case's
        # real settle_unstarted write stands in for the settlement's commit;
        # the real committed state is covered by the PostgreSQL test.
        listed = replace(
            record,
            claim_token_present=True,
            claim_owner_instance_id=worker._owner_instance_id,
            claim_expires_at=record.created_at,
            attempt=1,
        )
    expired = [listed]
    monkeypatch.setattr(authority, "list_expired_running", lambda *, limit: [expired.pop()] if expired else [])
    lease_authority = app.state.session_service.session_operation_authority
    if fault == "acquire":

        def failing_acquire(**_kwargs):
            raise error

        monkeypatch.setattr(lease_authority, "acquire", failing_acquire)
    elif own:

        def refused_acquire(**_kwargs):
            raise SessionOperationConflictError()

        actual_settle_unstarted = authority.settle_unstarted

        def failing_settle_own_lapsed(*, session_id, operation_id, owner_instance_id, failure, release_lapsed_fence):
            assert owner_instance_id == worker._owner_instance_id and release_lapsed_fence is True
            if fault == "own_lapsed_committed":
                actual_settle_unstarted(None, session_id=session_id, operation_id=operation_id, failure=failure)
            raise error

        monkeypatch.setattr(lease_authority, "acquire", refused_acquire)
        monkeypatch.setattr(authority, "settle_own_lapsed", failing_settle_own_lapsed)
    else:
        settled: list[str] = []
        monkeypatch.setattr(authority, "settle_lost", lambda **kwargs: settled.append(kwargs["operation_id"]))

        def failing_release(_context):
            assert settled == [record.operation_id], "release must follow the settle"
            raise error

        # A closing COMPOSE lease releases its fence through release_at_close.
        monkeypatch.setattr(lease_upkeep_authority(lease_authority), "release_at_close", failing_release)
    worker.start()
    return worker, worker._process_recovery.watchdog, engine, error, authority, record


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ("acquire", "release"))
async def test_poll_loop_escalates_on_a_transient_error_inside_a_reap_lease(tmp_path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    # An error inside a reap's session lease leaves its custody unknown: the
    # loop ends and the process restarts, as before.
    with capture_logs() as logs:
        worker, watchdog, engine, error, _authority, _record = await _poll_loop_reaping_one_lease(tmp_path, monkeypatch, fault=fault)
        try:
            assert await _until(lambda: worker._loop_task.done()), "an error inside a reap lease must end the poll loop"
            failure = worker._loop_task.exception()
            assert type(failure) is worker_module.ComposerReapCustodyUnknown
            assert failure.__cause__ is error
            assert await _until(lambda: bool(watchdog.signals))
            assert watchdog.reasons == [RecoveryReason.REQUIRED_WORKER_LOST]
        finally:
            await _stop_poll_loop(worker, engine)
    lost = [entry for entry in logs if entry["event"] == "composer_operation.worker_loop_lost"]
    assert [(entry["exc_class"], entry["cause_class"]) for entry in lost] == [("ComposerReapCustodyUnknown", "OperationalError")], (
        "the loop-lost log names the original driver class"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ("own_lapsed", "own_lapsed_committed"))
async def test_poll_loop_escalates_on_a_transient_error_from_an_own_lapsed_reap_settlement(
    tmp_path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    # An error from the reap's own-lapsed settlement ends the loop, whether or
    # not the settlement committed.
    worker, watchdog, engine, error, authority, record = await _poll_loop_reaping_one_lease(tmp_path, monkeypatch, fault=fault)
    try:
        assert await _until(lambda: worker._loop_task.done()), "an own-lapsed settlement error must end the poll loop"
        failure = worker._loop_task.exception()
        assert type(failure) is worker_module.ComposerReapCustodyUnknown
        assert failure.__cause__ is error
        assert await _until(lambda: bool(watchdog.signals))
        assert watchdog.reasons == [RecoveryReason.REQUIRED_WORKER_LOST]
        current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        expected_status = "failed" if fault == "own_lapsed_committed" else "queued"
        assert current is not None and current.status == expected_status, "the committed case's write landed; the other wrote nothing"
    finally:
        await _stop_poll_loop(worker, engine)


@pytest.mark.asyncio
async def test_poll_loop_retries_a_transient_error_from_a_custody_free_reap_statement(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # list_expired_queued holds no lease or fence: its transient error is
    # retried at the next scan like a claim error, and the job still runs.
    reap_errors: list[BaseException] = [_transient_claim_error()]
    record, worker, watchdog, authority, engine, scans = await _poll_loop_with_claim_failures(
        tmp_path, monkeypatch, [], queued_reap_failures=reap_errors
    )
    try:

        def completed() -> bool:
            current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
            return current is not None and current.status == "completed"

        assert await _until(lambda: completed() or worker._loop_task.done())
        assert not worker._loop_task.done(), f"a custody-free reap error ended the poll loop; recovery reasons {watchdog.reasons}"
        assert reap_errors == [] and completed(), "the failed reap must come first and the job must still run"
        assert scans, "the job was claimed by a later scan"
        assert watchdog.reasons == [] and watchdog.signals == []
    finally:
        await _stop_poll_loop(worker, engine)


def _damage_stored_operation(engine: Engine, record, damage: str) -> tuple[str, str]:
    """Damage one stored row below the owned writers; returns its stored identity."""
    jobs = composer_async_operations_table
    past = record.created_at
    running = {
        "status": "running",
        "claim_token": "lost-claim",
        "claim_owner_instance_id": "lost-instance",
        "attempt": 1,
        "session_operation_id": str(uuid4()),
        "session_operation_lease_token": "lost-lease",
        "session_operation_epoch": 1,
        "started_at": past,
    }
    # The owned contract admits no empty correlation id and no other operation id spelling.
    values = {
        "queued_field": {"request_id": "", "cancel_requested_at": past},
        "running_field": {**running, "request_id": ""},
        "queued_identity": {"operation_id": record.operation_id.upper()},
        "queued_timestamp": {"cancel_requested_at": past},
        "claimable_attempt": {"attempt": "none"},
        "claimable_field": {"request_id": ""},
        "claimable_body": {"request_json": "{}"},
        # Text that is not UTF-8, which the driver reports as an operational error.
        "claimable_text": {"request_id": literal_column("CAST(X'ff' AS TEXT)")},
        "queued_text": {"request_id": literal_column("CAST(X'ff' AS TEXT)"), "cancel_requested_at": past},
        "running_text": {**running, "request_id": literal_column("CAST(X'ff' AS TEXT)")},
    }[damage]
    where = (jobs.c.session_id == str(record.session_id), jobs.c.operation_id == record.operation_id)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_composer_async_operations_transition_guard")
        assert conn.execute(update(jobs).where(*where).values(**values)).rowcount == 1
        if damage == "queued_timestamp":
            changed = conn.exec_driver_sql(
                "UPDATE composer_async_operations SET updated_at = 'not a time' WHERE operation_id = ?", (record.operation_id,)
            )
            assert changed.rowcount == 1
    return str(record.session_id), str(values.get("operation_id", record.operation_id))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    (
        "queued_field",
        "running_field",
        "queued_identity",
        "queued_timestamp",
        "claimable_attempt",
        "claimable_field",
        "claimable_body",
        "claimable_text",
        "queued_text",
        "running_text",
    ),
)
async def test_unreadable_stored_operations_never_stop_the_worker(tmp_path, damage: str) -> None:
    # Two damaged rows, older than a sound job, fill the worker's whole scan
    # limit. A row its scan cannot decode is set aside and reported once; one that
    # can still be claimed ends as failed and tells its owner to send it again.
    # The sound job still runs and nothing asks the process to restart.
    app, service, engine, composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    stored = []
    for _ in range(2):
        damaged = await _admit(app, service, authority, operation_id="abcdef" + str(uuid4())[6:])
        stored.append(_damage_stored_operation(engine, damaged, damage))
    record = await _admit(app, service, authority, operation_id=str(uuid4()))
    worker = _worker(app, authority)
    watchdog = worker._process_recovery.watchdog
    polls = 0
    reap_once = worker.reap_once

    async def counted_reap_once():
        nonlocal polls
        polls += 1
        return await reap_once()

    worker.reap_once = counted_reap_once
    with capture_logs() as logs:
        worker.start()
        try:

            def completed() -> bool:
                current = authority.get(session_id=record.session_id, operation_id=record.operation_id)
                return current is not None and current.status == "completed"

            assert await _until(lambda: completed() or worker._loop_task.done())
            assert not worker._loop_task.done(), f"a damaged row ended the poll loop: {worker._loop_task.exception()!r}"
            assert completed() and composer.calls == 1
            # Longer than the run of failed polls that would end the worker.
            enough = polls + 2 * _POLL_MAX_CONSECUTIVE_TRANSIENT_FAILURES
            assert await _until(lambda: polls >= enough or worker._loop_task.done())
            assert not worker._loop_task.done()
            assert watchdog.reasons == [] and watchdog.signals == []
            if damage not in ("queued_identity", "claimable_body"):
                with pytest.raises((AuditIntegrityError, ValueError)):
                    authority.get(session_id=UUID(stored[0][0]), operation_id=stored[0][1])
            if damage == "claimable_body":
                for session_id, operation_id in stored:
                    ended = authority.get(session_id=UUID(session_id), operation_id=operation_id)
                    assert ended is not None and (ended.status, ended.failure_code) == ("failed", "http_error")
        finally:
            await _stop_poll_loop(worker, engine)
    reported = [entry for entry in logs if entry["event"] == "composer_operation.stored_row_set_aside"]
    unsettled = [entry for entry in logs if entry["event"] == "composer_operation.owner_unsettled"]
    unreadable = [entry for entry in logs if entry["event"] == "composer_operation.request_unreadable"]
    named = unreadable if damage == "claimable_body" else reported
    if damage == "queued_identity":
        # The log names an identity only in the spelling every writer stores.
        stored = [(session_id, "not a canonical UUID") for session_id, _operation_id in stored]
    assert sorted((entry["session_id"], entry["operation_id"]) for entry in named) == sorted(stored)
    assert unsettled == [] and len(reported) + len(unreadable) == len(stored)
    assert all(entry["log_level"] == "error" for entry in named)
