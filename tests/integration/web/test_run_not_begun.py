"""A worker entering the engine has not necessarily recorded the run."""

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.web.coordination.lifecycle import SessionStoreWaitEnded
from elspeth.web.execution import service
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.execution.settlement import RecoveryDeferralCause
from elspeth.web.landscape_access import read_audit_run_status
from tests.fixtures.landscape import expire_leader_seat
from tests.helpers.recovered_run_app import admit_runs, recovery_app
from tests.integration.web import test_run_outcome_follows_the_audit_record as outcome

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
