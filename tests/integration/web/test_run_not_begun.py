"""A worker entering the engine has not necessarily recorded the run."""

import asyncio
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import event, update
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.web import app as app_module
from elspeth.web.coordination.lifecycle import SessionStoreWaitEnded
from elspeth.web.execution import service, settlement
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.execution.settlement import RecoveryDeferralCause
from elspeth.web.landscape_access import read_audit_run_status
from elspeth.web.sessions.models import session_operation_fences_table
from tests.fixtures.landscape import expire_leader_seat
from tests.helpers.recovered_run_app import admit_runs, ended, kill_during_the_step_with_another_run_queued, recovery_app, request
from tests.integration.web import test_run_outcome_follows_the_audit_record as outcome
from tests.integration.web.test_recovery_one_run_alone import _STEP_ALLOWED

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
recovery_passes = outcome.recovery_passes


@pytest.fixture
def worker_finished(monkeypatch: pytest.MonkeyPatch) -> asyncio.Queue[None]:
    """A request for early recovery comes after the lease release becomes visible in Sessions."""
    finished: asyncio.Queue[None] = asyncio.Queue()
    finish = service.ExecutionServiceImpl._finish_execution_authority

    async def observe(*args: Any, **kwargs: Any) -> None:
        await finish(*args, **kwargs)
        finished.put_nowait(None)

    monkeypatch.setattr(service.ExecutionServiceImpl, "_finish_execution_authority", observe)
    return finished


@pytest.mark.parametrize("fault", ["engine", "engine_pool", "commit", "refused_read", "full", "session_wait", "wrapped_pool"])
async def test_only_a_periodic_pass_retries_an_unrecorded_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    recovery_passes: list[RunRecoveryCoordinator],
    worker_finished: asyncio.Queue[None],
) -> None:
    app = recovery_app(tmp_path)
    with structlog.testing.capture_logs() as logs:
        async with app.router.lifespan_context(app):
            execution = app.state.execution_service
            coordinator = recovery_passes[0]
            original = service.Orchestrator.run
            calls: list[str] = []
            reads: list[str] = []
            requests: list[str] = []
            restored = False
            error = outcome._store_error(app.state.session_engine, tmp_path, "full" if fault == "refused_read" else "busy")

            def begin(self: service.Orchestrator, *args: Any, **kwargs: Any) -> Any:
                calls.append(kwargs["run_id"])
                if restored:
                    return original(self, *args, **kwargs)
                if fault == "full":
                    # Refuse the engine's first write on every entry until the operator restores writes.
                    def refuse(cursor: sqlite3.Cursor, statement: str, *args: object) -> None:
                        if statement.startswith("INSERT INTO runs "):
                            cursor.execute("PRAGMA query_only=ON")

                    event.listen(self._db.engine, "do_execute", refuse)
                    return original(self, *args, **kwargs)
                if fault == "engine_pool":
                    # An empty pool carries no identity and cannot prove an output failure.
                    raise PoolTimeoutError("output pool away")
                if fault == "commit":
                    raise PayloadCommitUnknown("commit reply lost")
                if fault == "refused_read":
                    raise ValueError("configuration error")
                if fault == "session_wait":
                    raise SessionStoreWaitEnded()
                if fault == "wrapped_pool":
                    raise LandscapeRecordError("recording failed") from PoolTimeoutError()
                # A known Sessions error remains a store fault after engine handoff.
                raise error

            def observe(settings: Any, run_id: str) -> Any:
                reads.append(run_id)
                if len(reads) == 1:
                    if fault == "commit":
                        raise PoolTimeoutError()
                    if fault == "refused_read":
                        raise error
                return read_audit_run_status(settings, run_id)

            monkeypatch.setattr(service.Orchestrator, "run", begin)
            monkeypatch.setattr(service, "read_audit_run_status", observe)
            monkeypatch.setattr(execution._early_recovery_passes, "request", requests.append)
            (run,) = await admit_runs(app, tmp_path, 1)
            await asyncio.wait_for(worker_finished.get(), 60)
            await outcome._released(app, run.id)
            sessions = app.state.session_service
            assert reads == [str(run.id)]
            assert requests == []
            assert read_audit_run_status(app.state.settings, str(run.id)) is None
            for _ in range(3):
                await coordinator.recover(early=True)
                await outcome._released(app, run.id)
            assert calls == [str(run.id)]
            assert (await sessions.get_run(run.id)).status == "running"
            assert await sessions.list_run_events(run.id) == []
            if fault == "full":
                await outcome._check_hold(app, run, "storage")
                for attempt in (2, 3):
                    await coordinator.recover()
                    await asyncio.wait_for(worker_finished.get(), 60)
                    await outcome._released(app, run.id)
                    assert calls == [str(run.id)] * attempt
                    assert requests == []
                outcome._one_hold(logs, run.id, RecoveryDeferralCause.STORE_WRITE_REFUSED)
            restored = True
            await outcome._completed_on_next_pass(app, run.id, coordinator)
            assert calls == [str(run.id)] * (4 if fault == "full" else 2)
            assert [p.read_text().splitlines() for p in (tmp_path / "outputs").rglob("output*") if p.is_file()] == [
                ["value", "row-of-run-0"]
            ]


async def test_saved_start_with_lost_reply_is_continued_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovery_passes: list[RunRecoveryCoordinator], worker_finished: asyncio.Queue[None]
) -> None:
    app = recovery_app(tmp_path)
    async with app.router.lifespan_context(app):
        original = service.Orchestrator.run
        saved: list[str] = []

        def begin(self: service.Orchestrator, *args: Any, **kwargs: Any) -> Any:
            engine = self._db.engine
            inserted = False
            commit = engine.dialect.do_commit

            @event.listens_for(engine, "do_execute")
            def observe(cursor: object, statement: str, *args: object) -> None:
                nonlocal inserted
                if statement.startswith("INSERT INTO runs "):
                    inserted = True

            def lose_reply(connection: Any) -> None:
                commit(connection)
                if inserted and not saved:
                    saved.append(kwargs["run_id"])
                    failure = sqlite3.OperationalError("lost commit reply")
                    failure.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ
                    raise failure

            monkeypatch.setattr(engine.dialect, "do_commit", lose_reply)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(service.Orchestrator, "run", begin)
        requests: list[str] = []
        monkeypatch.setattr(app.state.execution_service._early_recovery_passes, "request", requests.append)
        (run,) = await admit_runs(app, tmp_path, 1)
        await asyncio.wait_for(worker_finished.get(), 60)
        await outcome._released(app, run.id)
        assert saved == requests == [str(run.id)]
        assert read_audit_run_status(app.state.settings, str(run.id)) is RunStatus.RUNNING
        with LandscapeDB.from_url(app.state.settings.get_landscape_url(), create_tables=False) as db:
            expire_leader_seat(db, str(run.id))
        await outcome._completed_on_next_pass(app, run.id, recovery_passes[0])
        assert [p.read_text().splitlines() for p in (tmp_path / "outputs").rglob("output*") if p.is_file()] == [["value", "row-of-run-0"]]


async def test_a_run_that_a_lost_server_left_queued_starts_before_the_periodic_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    begun, queued = await kill_during_the_step_with_another_run_queued(monkeypatch, tmp_path, **_STEP_ALLOWED)
    app = recovery_app(tmp_path, **_STEP_ALLOWED)
    assert app.state.settings.orphan_run_check_interval_seconds > 60
    # The leases of the lost server still count when the next server first looks.
    with app.state.session_engine.begin() as conn:
        conn.execute(update(session_operation_fences_table).values(lease_expires_at=datetime.now(UTC) + timedelta(seconds=5)))
    monkeypatch.setattr(app_module, "_EARLY_PASS_RETRY_SECONDS", 6.0)
    async with app.router.lifespan_context(app):
        for run in (begun, queued):
            assert (await asyncio.wait_for(ended(app, run), 60)).status == "completed"


@pytest.mark.parametrize("restored", [True, False])
async def test_a_cancel_beside_a_refused_first_write_needs_no_periodic_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restored: bool, recovery_passes: list[RunRecoveryCoordinator]
) -> None:
    refuses = threading.Event()
    refuses.set()
    writing, go_on = threading.Event(), threading.Event()
    opened = service.open_landscape_db
    refusals: list[str] = []

    def open_worker(*args: Any, **kwargs: Any) -> LandscapeDB:
        db = opened(*args, **kwargs)

        def refuse(cursor: sqlite3.Cursor, statement: str, *args: object) -> None:
            if refuses.is_set() and statement.startswith("INSERT INTO runs "):
                refusals.append(statement)
                writing.set()
                assert go_on.wait(60)
                if restored:
                    refuses.clear()
                error = sqlite3.OperationalError("database or disk is full")
                error.sqlite_errorcode = sqlite3.SQLITE_FULL
                raise error

        event.listen(db.engine, "do_execute", refuse)
        return db

    monkeypatch.setattr(service, "open_landscape_db", open_worker)
    app = recovery_app(tmp_path)
    async with app.router.lifespan_context(app):
        (run,) = await admit_runs(app, tmp_path, 1)
        assert await asyncio.to_thread(writing.wait, 60)
        assert (await request(app, "POST", f"/api/runs/{run.id}/cancel")).status_code == 200
        go_on.set()
        if not restored:
            await outcome._released(app, run.id)
            for _ in range(3):
                await recovery_passes[0].recover(early=True)
                await outcome._released(app, run.id)
            assert (await app.state.session_service.get_run(run.id)).status == "running"
            await outcome._check_hold(app, run, "storage", cancelling=True)
            cancelling = await app.state.session_service.get_run(run.id)
            assert settlement.hold_that_applies(cancelling, "access") is None
            assert settlement.hold_that_applies(cancelling, "waiting") is None
            assert settlement.hold_that_applies(cancelling, "cannot_continue") is None
            # One attempt per pass that was asked for: a refusal asks for no pass itself.
            asked_by_the_worker = 1
            assert len(refusals) <= 1 + asked_by_the_worker + 3
            refuses.clear()
            await recovery_passes[0].recover()
        assert (await asyncio.wait_for(ended(app, run), 60)).status == "cancelled"
        assert read_audit_run_status(app.state.settings, str(run.id)) is RunStatus.INTERRUPTED
